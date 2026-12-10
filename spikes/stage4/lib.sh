#!/usr/bin/env bash
# Shared helpers for stage 4 checks. All names and values are invented test data.
# Every Docker object created here is named "fwprep-*"; cleanup removes only those names.
set -euo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
WORK=$HERE/.work                       # throwaway compose working dirs, removed by cleanup
CLI_IMG=docker:29.1-cli                # Compose CLI plugin, as an agent would run it
BB=busybox:1.37
PFX=fwprep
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
# Remove only fwprep-* containers, volumes, networks, images, plus the work dir.
cleanup() {
  local c
  c=$(docker ps -a --format '{{.Names}}' | grep '^fwprep-' || true)
  [ -n "$c" ] && docker rm -f -v $c >/dev/null 2>&1 || true
  c=$(docker volume ls -q | grep '^fwprep-' || true); [ -n "$c" ] && docker volume rm $c >/dev/null 2>&1 || true
  c=$(docker network ls --format '{{.Name}}' | grep '^fwprep-' || true); [ -n "$c" ] && docker network rm $c >/dev/null 2>&1 || true
  c=$(docker images --format '{{.Repository}}:{{.Tag}}' | grep '^fwprep-' || true); [ -n "$c" ] && docker rmi $c >/dev/null 2>&1 || true
  # files written by containers may be root-owned: delete from inside a container
  [ -d "$WORK" ] && docker run --rm --name "$PFX-rm-$$" -v "$HERE:/h" $BB rm -rf /h/.work || true
}
# fresh <name>: new empty work dir copied from compose/<template> if given
fresh() { mkdir -p "$WORK"; rm -rf "${WORK:?}/$1"; if [ -n "${2:-}" ]; then cp -r "$HERE/compose/$2" "$WORK/$1"; else mkdir -p "$WORK/$1"; fi; }
