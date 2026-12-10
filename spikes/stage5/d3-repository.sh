#!/usr/bin/env bash
# D3: repository lifecycle owned by the central. "restic -r rclone:DEST:<path>" spawns
# "rclone serve restic --stdio" with the destination taken from environment variables;
# init on every destination kind, open/verify, exit codes, init twice, any password string,
# chunker parameters for a later "restic copy" (phase 3), repository layout per stack.
# Usage: d3-repository.sh [kind...]   (default: local smb sftp ftpes garage minio)
source "$(dirname "$0")/lib.sh"
net_up; certs
KINDS=${*:-local smb sftp ftpes garage minio}
docker volume create $PFX-d1-local >/dev/null
docker run --rm --name "$(uniq_name chown)" -v $PFX-d1-local:/v $ALPINE_IMG chown $APP_UID:$APP_UID /v
R1=0193a5e0-3333-7000-8000-0000000000e1

echo "=== init by the central on each destination kind (rclone spawned by restic, env config only)"
for k in $KINDS; do
  env_kind "$k"; root=$(root_of "$k"); export CENTRAL_DOCKER_ARGS; CENTRAL_DOCKER_ARGS=$(kind_args "$k")
  if out=$(central_restic "$WORK/env.$k" "DEST:$root/repos/$R1" init 2>&1); then
    pass "$k: restic init through rclone: backend ($(echo "$out" | grep -o 'created restic repository [0-9a-f]*' || true))"
  else fail "$k: init: $(echo "$out" | tail -1)"; fi
  echo "$out" | grep -qi 'config file.*not found' && fail "$k: rclone looked for a config file" || true
  v=$(central_restic "$WORK/env.$k" "DEST:$root/repos/$R1" cat config --json 2>/dev/null | python3 -c 'import json,sys; c=json.load(sys.stdin); print(c["version"], c["chunker_polynomial"])') \
    && pass "$k: repository opens (cat config: version ${v% *}, chunker polynomial ${v#* })" || fail "$k: open"
  if central_restic "$WORK/env.$k" "DEST:$root/repos/$R1" init >/dev/null 2>&1; then rc_=0; else rc_=$?; fi
  [ $rc_ != 0 ] && pass "$k: second init on the same path refused (exit $rc_)" || fail "$k: second init succeeded"
  mapfile -t E < "$WORK/env.$k"; RC_DOCKER_ARGS=$CENTRAL_DOCKER_ARGS rc "${E[@]}" -- -q purge "DEST:$root" >/dev/null 2>&1 || true
done
export CENTRAL_DOCKER_ARGS="-v $PFX-d1-local:/dest"
L="$WORK/env.local"; env_kind local

echo "=== exit codes (restic 0.20.0)"
set +e
central_restic "$L" DEST:/dest/repos/does-not-exist snapshots -q >/dev/null 2>&1; e=$?
[ $e = 10 ] && pass "missing repository: exit 10" || fail "missing repository: exit $e"
central_restic "$L" DEST:/dest/repos/$R1 init -q >/dev/null 2>&1
RPW=wrong-password central_restic "$L" DEST:/dest/repos/$R1 snapshots -q >/dev/null 2>&1; e=$?
[ $e = 12 ] && pass "wrong password: exit 12" || fail "wrong password: exit $e"
central_restic "$L" DEST:/dest/repos/$R1 init -q >/dev/null 2>&1; e=$?
note "init on an existing repository: exit $e ($(central_restic "$L" DEST:/dest/repos/$R1 init 2>&1 | grep -i -o 'config file already exists' | head -1))"
set -e
docker run --rm --name "$(uniq_name ls)" -v $PFX-d1-local:/d:ro $ALPINE_IMG sh -c "ls /d/repos/$R1/keys | wc -l" | grep -qx 1 \
  && pass "second init left the repository untouched (one key)" || fail "keys changed"

echo "=== password: any string"
R2=0193a5e0-3333-7000-8000-0000000000e2
RPW="$TRICKY_PW" central_restic "$L" DEST:/dest/repos/$R2 init -q >/dev/null && RPW="$TRICKY_PW" central_restic "$L" DEST:/dest/repos/$R2 cat config >/dev/null \
  && pass "password with , : \" \$ and space (environment variable) creates and opens a repository" || fail "tricky password"
note "HKDF password used elsewhere: 43 characters base64url (key-derivation test vector)"

echo "=== chunker parameters for restic copy (phase 3 secondary destinations)"
P=0193a5e0-3333-7000-8000-0000000000f0; S=0193a5e0-3333-7000-8000-0000000000f1; S2=0193a5e0-3333-7000-8000-0000000000f2
PW_P=$REPO_PW; PW_S=different-test-only-password
RPW=$PW_P central_restic "$L" DEST:/dest/repos/$P init -q >/dev/null
CENTRAL_DOCKER_ARGS="$CENTRAL_DOCKER_ARGS -e RESTIC_FROM_PASSWORD=$PW_P" RPW=$PW_S \
  central_restic "$L" DEST:/dest/repos/$S init -q --from-repo rclone:DEST:/dest/repos/$P --copy-chunker-params >/dev/null
RPW=$PW_S central_restic "$L" DEST:/dest/repos/$S2 init -q >/dev/null
poly() { RPW=$2 central_restic "$L" DEST:/dest/repos/$1 cat config --json | python3 -c 'import json,sys; print(json.load(sys.stdin)["chunker_polynomial"])'; }
pp=$(poly $P $PW_P); ps=$(poly $S $PW_S); ps2=$(poly $S2 $PW_S)
[ "$pp" = "$ps" ] && [ "$pp" != "$ps2" ] && pass "init --from-repo --copy-chunker-params copies the polynomial ($pp); a plain init gets another ($ps2)" || fail "polynomials $pp $ps $ps2"
data_vol $PFX-d3-data 60
DATA="$CENTRAL_DOCKER_ARGS -v $PFX-d3-data:/data:ro"
CENTRAL_DOCKER_ARGS=$DATA RPW=$PW_P central_restic "$L" DEST:/dest/repos/$P backup -q /data >/dev/null
for t in $S $S2; do
  CENTRAL_DOCKER_ARGS="$CENTRAL_DOCKER_ARGS -e RESTIC_FROM_PASSWORD=$PW_P" RPW=$PW_S central_restic "$L" DEST:/dest/repos/$t copy -q --from-repo rclone:DEST:/dest/repos/$P >/dev/null
done
pass "restic copy primary -> both secondaries (different passwords)"
# If a secondary is promoted (primary lost), nodes back up into it directly: same data again.
added() { CENTRAL_DOCKER_ARGS=$DATA RPW=$PW_S central_restic "$L" DEST:/dest/repos/$1 backup --json /data | python3 -c '
import json,sys
for l in sys.stdin:
    d=json.loads(l)
    if d.get("message_type")=="summary": print(d["data_added"])'; }
a1=$(added $S); a2=$(added $S2)
note "direct backup of the same 60 MB into the copied repository: data_added=$a1 bytes (copied params) vs $a2 bytes (own params)"
[ "$a1" -lt 1000000 ] && [ "$a2" -gt 50000000 ] && pass "same chunker params: data deduplicated after promotion; own params: everything uploaded again" || fail "chunker dedup $a1 $a2"

echo "=== layout: catalog outside the root served to nodes"
CAT=DEST:/dest/catalog
central_restic "$L" $CAT init -q >/dev/null && pass "catalog repository at <root>/catalog, stack repositories at <root>/repos/<repository-uuid>"
vol_owned $PFX-sock
docker rm -f -v $PFX-d3-serve >/dev/null 2>&1 || true
docker run -d --name $PFX-d3-serve --network $NET -u $APP_UID:$APP_UID -v $PFX-d1-local:/dest -e RCLONE_CONFIG_DEST_TYPE=local \
  $RCLONE_IMG --config "" serve restic --append-only --addr :8080 DEST:/dest/repos >/dev/null; sleep 2
for p in "/../catalog/config" "/%2e%2e/catalog/config" "/$R1/../../catalog/config" "/..%2fcatalog/config"; do
  c=$(docker run --rm --name "$(uniq_name curl)" --network $NET $CURL_IMG -s --path-as-is -o /dev/null -w '%{http_code}' "http://$PFX-d3-serve:8080$p") || true
  [ "$c" != 200 ] && pass "rclone serve restic, direct (no Caddy): $p -> $c" || fail "rclone served $p"
done
c=$(docker run --rm --name "$(uniq_name curl)" --network $NET $CURL_IMG -s -o /dev/null -w '%{http_code}' "http://$PFX-d3-serve:8080/$R1/config")
[ "$c" = 200 ] && pass "control: /$R1/config -> 200" || fail "control $c"
docker rm -f -v $PFX-d3-serve >/dev/null

[ "${FW_KEEP:-}" = 1 ] || cleanup
exit $FAILED
