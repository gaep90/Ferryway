#!/usr/bin/env bash
# K7: Engine API versions accepted by this daemon, and what changes when a client speaks the
# API level of Docker Engine 28 (1.48-1.51). This is the daemon down-converting its answers,
# not a real Engine 28: an Engine 28 daemon is not started here.
source "$(dirname "$0")/lib.sh"; FAILED=0; trap cleanup EXIT; cleanup
api /version | python3 -c 'import json,sys; d=json.load(sys.stdin); print("server: Version=%s ApiVersion=%s MinAPIVersion=%s" % (d["Version"], d["ApiVersion"], d["MinAPIVersion"]))'
MIN=$(api /version | python3 -c 'import json,sys; print(json.load(sys.stdin)["MinAPIVersion"])')
MAX=$(api /version | python3 -c 'import json,sys; print(json.load(sys.stdin)["ApiVersion"])')
code() { curl -s -o $WORK/k7-resp -w '%{http_code}' --unix-socket /var/run/docker.sock "http://localhost$1"; }
mkdir -p $WORK
for v in 1.24 1.39 1.40 1.44 1.48 1.51 1.52 $MAX 1.99; do
  c=$(code /v$v/version); echo "  GET /v$v/version -> $c $( [ "$c" != 200 ] && head -c 160 $WORK/k7-resp)"; done
[ "$(code /v1.48/version)" = 200 ] && [ "$(code /v1.51/version)" = 200 ] && pass "API 1.48-1.51 (Engine 28.x) accepted by this daemon" || fail "1.48"
[ "$(code /v$(echo $MIN | awk -F. '{printf "%d.%d", $1, $2-1}')/version)" != 200 ] && pass "below MinAPIVersion refused" || fail "below min"
echo "== field differences, API 1.48 vs $MAX (busybox container and image)"
docker create --name fwprep-k7-c --health-cmd true $BB sleep 1 >/dev/null
keys() { api "$1" | python3 -c '
import json,sys
d=json.load(sys.stdin); out=set()
def walk(o,p):
    if isinstance(o,dict):
        for k,v in o.items(): out.add(p+k); walk(v,p+k+".") if k in ("HostConfig","Config","State","NetworkSettings","Identity") else None
walk(d,""); print("\n".join(sorted(out)))'; }
for obj in "containers/fwprep-k7-c" "images/$BB"; do
  diff <(keys /v1.48/$obj/json) <(keys /v$MAX/$obj/json) | grep '^[<>]' | sed "s|^<|  only in 1.48: $obj:|;s|^>|  only in $MAX: $obj:|" || true
done
echo "== CLI and Compose pinned to API 1.48 (DOCKER_API_VERSION)"
DOCKER_API_VERSION=1.48 docker version --format '  docker CLI: client API {{.Client.APIVersion}} -> server {{.Server.APIVersion}}' 2>&1 || fail "CLI at 1.48"
fresh fwprep-k7 k2
docker run --rm --name fwprep-k7-cli -e DOCKER_API_VERSION=1.48 -v /var/run/docker.sock:/var/run/docker.sock -v "$WORK:$WORK" -w $WORK/fwprep-k7 \
  $CLI_IMG docker compose up -d 2>&1 | tail -1
[ "$(docker inspect fwprep-k7-app-1 --format '{{.State.Status}}')" = running ] && pass "Compose $(dc $WORK version --short) works when limited to API 1.48" || fail "compose at 1.48"
dc $WORK -p fwprep-k7 down -v >/dev/null 2>&1 || true
exit $FAILED
