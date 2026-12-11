#!/usr/bin/env bash
# K13: the Compose plugin binary without the Docker CLI (Q12). The pinned image
# docker/compose-bin:v5.8.0 is a scratch image holding only /docker-compose: it stands in for the
# agent's scratch image. 1) deploy a project with that binary and the socket; 2) the definition
# helper profile (no socket, no network, read-only rootfs, CapDrop ALL + DAC_READ_SEARCH,
# no-new-privileges, tmpfs /tmp, files owned by another uid) computes `config --hash`;
# 3) what the binary needs (HOME, DOCKER_CONFIG, DOCKER_HOST); 4) size of Compose versus the
# static Docker CLI for amd64 and arm64 (downloads go to the git-ignored work dir).
PFX=fw-s4; source "$(dirname "$0")/lib.sh"; FAILED=0; trap cleanup EXIT; cleanup
D=$WORK/fw-s4-k13; fresh fw-s4-k13 k2; printf 'GREETING=from-alt-env\n' > "$D/alt.env"
CB=$COMPOSE_BIN_IMG
sock() { docker run --rm --name $PFX-k13-c-$RANDOM -v /var/run/docker.sock:/var/run/docker.sock -v "$WORK:$WORK" -w "$D" --entrypoint /docker-compose $CB "$@"; }
sock -p fw-s4-k13 up -d 2>&1 | tail -1
sock -p fw-s4-k13e --env-file "$D/alt.env" up -d 2>&1 | tail -1
[ "$(docker inspect fw-s4-k13-app-1 --format '{{.State.Status}}')" = running ] \
  && pass "standalone binary in a scratch image deploys with the socket and no DOCKER_HOST, HOME or config" || fail "standalone up"
n=$(sock -p fw-s4-k13 ps --format json | grep -o '"Service"' | wc -l)
[ "$n" = 2 ] && pass "standalone binary: ps lists the project's 2 services" || fail "ps ($n)"
note "labels: compose version=$(label fw-s4-k13-app-1 com.docker.compose.version), environment_file of k13e=$(label fw-s4-k13e-app-1 com.docker.compose.project.environment_file | mask)"
# files now owned by another uid, .env and env files 0600, directory 0700
docker run --rm --name $PFX-k13-own -v "$WORK:$WORK" $BB sh -c "chown -R 1234:1234 $D && chmod 0700 $D && chmod 0600 $D/.env $D/app.env $D/alt.env"
helper() {   # helper <extra docker args> -- <compose args>
  local a=(); while [ "$1" != "--" ]; do a+=("$1"); shift; done; shift
  docker run --rm --name $PFX-k13-h-$RANDOM --network none --read-only --cap-drop ALL --security-opt no-new-privileges \
    --tmpfs /tmp --mount "type=bind,src=$D,dst=$D,readonly" -w / "${a[@]}" --entrypoint /docker-compose $CB "$@"
}
cmp_hash() {   # cmp_hash <project> <label> <extra docker args> -- <extra compose args>
  local p=$1 l=$2; shift 2; local a=(); while [ "$1" != "--" ]; do a+=("$1"); shift; done; shift
  local out ok=1 s; out=$(helper "${a[@]}" -- -p $p --project-directory "$D" -f "$D/compose.yaml" "$@" config --hash '*' 2>&1)
  for s in app web; do [ "$(echo "$out" | awk -v s=$s '$1==s{print $2}')" = "$(label $p-$s-1 com.docker.compose.config-hash)" ] || ok=0; done
  [ $ok = 1 ] && pass "$l: hashes equal both services' labels" || { fail "$l"; echo "$out" | head -3 | sed 's/^/    /' | mask; }
}
cmp_hash fw-s4-k13 "helper profile, CapDrop ALL + DAC_READ_SEARCH" --cap-add DAC_READ_SEARCH --
cmp_hash fw-s4-k13e "same, project deployed with --env-file" --cap-add DAC_READ_SEARCH -- --env-file "$D/alt.env"
cmp_hash fw-s4-k13 "same, HOME=/nonexistent and DOCKER_CONFIG unset" --cap-add DAC_READ_SEARCH -e HOME=/nonexistent --
cmp_hash fw-s4-k13 "same, DOCKER_CONFIG=/tmp/none" --cap-add DAC_READ_SEARCH -e DOCKER_CONFIG=/tmp/none --
out=$(helper -- -p fw-s4-k13 --project-directory "$D" -f "$D/compose.yaml" config --hash '*' 2>&1 || true)
echo "$out" | grep -qi "permission denied" && pass "without DAC_READ_SEARCH the helper cannot read the files (negative control)" || { fail "negative control"; echo "$out" | head -2 | mask; }
note "helper, plugin metadata call: $(helper -- docker-cli-plugin-metadata 2>&1 | tr -d '\n ' | head -c 160)"
note "helper, version: $(helper -- version 2>&1)"
sock -p fw-s4-k13 down -v >/dev/null 2>&1; sock -p fw-s4-k13e down -v >/dev/null 2>&1
docker run --rm --name $PFX-k13-own2 -v "$WORK:$WORK" $BB chown -R "$(id -u):$(id -g)" "$D"
echo "== sizes (uncompressed binary, gzip -9)"
mkdir -p "$WORK/dl"
for arch in x86_64:x86_64 aarch64:aarch64; do a=${arch%%:*}
  curl -sfL -o "$WORK/dl/compose-$a" "https://github.com/docker/compose/releases/download/v5.8.0/docker-compose-linux-$a" || fail "download compose $a"
  curl -sfL -o "$WORK/dl/docker-$a.tgz" "https://download.docker.com/linux/static/stable/$a/docker-29.10.0.tgz" || fail "download docker $a"
  tar -xzf "$WORK/dl/docker-$a.tgz" -C "$WORK/dl" docker/docker && mv "$WORK/dl/docker/docker" "$WORK/dl/docker-cli-$a"
  for f in compose-$a docker-cli-$a; do
    note "$(awk -v f=$f -v a="$(stat -c %s "$WORK/dl/$f")" -v b="$(gzip -9 -c "$WORK/dl/$f" | wc -c)" 'BEGIN{printf "%-20s %6.1f MiB  gzip %6.1f MiB", f, a/1048576, b/1048576}')"
  done
done
cmp -s "$WORK/dl/compose-x86_64" <(docker create --name $PFX-k13-x $CB x >/dev/null; docker cp $PFX-k13-x:/docker-compose - | tar -xO; docker rm $PFX-k13-x >/dev/null) \
  && note "release binary (x86_64) is byte-identical to /docker-compose in $CB" || note "release binary differs from the image's binary"
note "agent image today: $(docker image inspect ferryway-agent:dev --format '{{.Size}}' 2>/dev/null | awk '{printf "%.1f MiB", $1/1048576}') (ferryway-agent:dev, if built)"
exit $FAILED
