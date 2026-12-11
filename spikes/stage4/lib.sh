#!/usr/bin/env bash
# Shared helpers for stage 4 checks. All names and values are invented test data.
# Every Docker object created here is named "$PFX-*" (K1-K7: "fwprep", K8+: "fw-s4", set before
# sourcing); cleanup removes only those names.
set -euo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
WORK=$HERE/.work                       # throwaway compose working dirs, removed by cleanup
CLI_IMG=docker:29.1-cli                # Compose CLI plugin, as an agent would run it
BB=busybox:1.37
PFX=${PFX:-fwprep}
pass() { echo "PASS: $*"; }
fail() { echo "FAIL: $*"; FAILED=1; }
note() { echo "  $*"; }
mask() { sed -e "s#$WORK#<work>#g" -e "s#$HERE#<spike>#g"; }   # never print host paths
# dc <dir> <compose args...>: Compose CLI from the pinned image, socket and $WORK mounted at
# the same absolute path (so labels carry host paths, as with a host-installed Compose).
dc() {
  local d=$1; shift; mkdir -p "$WORK"   # must exist, or Docker creates it root-owned
  docker run --rm --name "$PFX-cli-$$-$RANDOM" -v /var/run/docker.sock:/var/run/docker.sock \
    -v "$WORK:$WORK" -w "$d" "$CLI_IMG" docker compose "$@"
}
# labels <container>: Compose labels, one per line, sorted, host paths masked
labels() {
  docker inspect "$1" --format '{{json .Config.Labels}}' | python3 -c '
import json,sys
for k,v in sorted((json.load(sys.stdin) or {}).items()):
    if k.startswith("com.docker.compose."): print(f"    {k}={v}")' | mask
}
label() { docker inspect "$1" --format "{{index .Config.Labels \"$2\"}}"; }
# api <path>: raw Engine API over the socket (no version prefix unless given)
api() { curl -s --unix-socket /var/run/docker.sock "http://localhost$1"; }
# Remove only $PFX-* containers, volumes, networks, images, plus the work dir.
cleanup() {
  local c
  c=$(docker ps -a --format '{{.Names}}' | grep "^$PFX-" || true)
  [ -n "$c" ] && docker rm -f -v $c >/dev/null 2>&1 || true
  c=$(docker volume ls -q | grep "^$PFX-" || true); [ -n "$c" ] && docker volume rm $c >/dev/null 2>&1 || true
  c=$(docker network ls --format '{{.Name}}' | grep "^$PFX-" || true); [ -n "$c" ] && docker network rm $c >/dev/null 2>&1 || true
  c=$(docker images --format '{{.Repository}}:{{.Tag}}' | grep "^$PFX-" || true); [ -n "$c" ] && docker rmi $c >/dev/null 2>&1 || true
  # files written by containers may be root-owned: delete from inside a container
  [ -d "$WORK" ] && docker run --rm --name "$PFX-rm-$$" -v "$HERE:/h" $BB rm -rf /h/.work || true
}
# fresh <name>: new empty work dir copied from compose/<template> if given
fresh() { mkdir -p "$WORK"; rm -rf "${WORK:?}/$1"; if [ -n "${2:-}" ]; then cp -r "$HERE/compose/$2" "$WORK/$1"; else mkdir -p "$WORK/$1"; fi; }
# --- K8+ helpers (PFX=fw-s4) ---
COMPOSE_BIN_IMG=docker/compose-bin:v5.8.0   # scratch image holding only /docker-compose
PY_IMG=python:3.13-slim                     # the central's runtime image (./dev)
# net: private network for K8+ objects; nothing is published outside it unless a script says so
net() { docker network inspect "$PFX-net" >/dev/null 2>&1 || docker network create "$PFX-net" >/dev/null; }
# dind <name> <image>: privileged Docker-in-Docker daemon, API on tcp://<name>:2375 inside $PFX-net only
dind() {
  net; docker run -d --privileged --name "$1" --network "$PFX-net" -e DOCKER_TLS_CERTDIR= \
    -v "$1-data:/var/lib/docker" "$2" --host=tcp://0.0.0.0:2375 --host=unix:///var/run/docker.sock --tls=false >/dev/null
  local i; for i in $(seq 90); do docker exec "$1" docker version >/dev/null 2>&1 && return 0; sleep 1; done
  echo "dind $1 did not start"; docker logs "$1" 2>&1 | tail -5; return 1
}
# compose_bin: copy the standalone Compose binary to $WORK/bin/docker-compose
compose_bin() {
  mkdir -p "$WORK/bin"; docker create --name "$PFX-bin-$$" "$COMPOSE_BIN_IMG" x >/dev/null
  docker cp "$PFX-bin-$$:/docker-compose" "$WORK/bin/docker-compose" >/dev/null; docker rm "$PFX-bin-$$" >/dev/null
}
# pyrun <script> <args>: run a spike Python script in the central's runtime image on $PFX-net
# (passes SETUP_TOKEN, HOST_ENGINE_ID, DIGEST_REF, CA_FILE when set; out/ is writable)
pyrun() {
  net; docker run --rm --name "$PFX-py-$$-$RANDOM" --network "$PFX-net" -u "$(id -u):$(id -g)" -v "$HERE:$HERE:ro" \
    -v "$HERE/out:$HERE/out" -e SETUP_TOKEN -e HOST_ENGINE_ID -e DIGEST_REF -e CA_FILE "$PY_IMG" python3 -I "$@"
}
# setup_token <container>: Portainer's first-admin setup token from its logs (never printed)
setup_token() {
  local t="" i; for i in $(seq 60); do sleep 1
    t=$(docker logs "$1" 2>&1 | sed "s/\x1b\[[0-9;]*m//g" | grep -o "setup_token=\[\?[A-Za-z0-9_-]*" | head -1 | sed "s/.*=\[\?//" || true)
    [ -n "$t" ] && break; done; echo "$t"
}
# hub_digest <library repo> <tag>: index digest of an official image on Docker Hub (registry API v2)
hub_digest() {
  local tok; tok=$(curl -s "https://auth.docker.io/token?service=registry.docker.io&scope=repository:library/$1:pull" | python3 -c 'import json,sys; print(json.load(sys.stdin)["token"])')
  curl -sI -H "Authorization: Bearer $tok" -H "Accept: application/vnd.oci.image.index.v1+json" \
    -H "Accept: application/vnd.docker.distribution.manifest.list.v2+json" \
    "https://registry-1.docker.io/v2/library/$1/manifests/$2" | tr -d '\r' | awk -F': ' 'tolower($1)=="docker-content-digest"{print $2}'
}
# to_dind <dind> <image>...: copy images from this host into a dind daemon (no registry pull)
to_dind() { local n=$1; shift; docker save "$@" | docker exec -i "$n" docker load -q >/dev/null; }
