#!/usr/bin/env bash
# Shared helpers for the phase 2 (migration, agent side) checks. All names and values are
# invented test data (RFC 5737 addresses, example names). Every Docker object created on this
# host is named "$PFX-*" and only those are removed. The "nodes" are privileged Docker-in-Docker
# daemons on a private network: listeners, dummy interfaces and daemon restarts happen inside
# them, never on this host. No host port is published.
set -euo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../.." && pwd)
PFX=${PFX:-p2-design-agent}
NET=$PFX-net
WORK=$ROOT/.cache/$PFX-work            # throwaway files (ignored /.cache/), removed by cleanup
BB=busybox:1.37
RESTIC_IMG=restic/restic:0.20.0
REG_IMG=registry:3.0.0
DIND28=docker:28.0.4-dind              # Engine 28.0.4, API 1.48, classic overlay2 store
DIND29=docker:29.10.0-dind             # Engine 29.10.0, API 1.57, containerd store
TEST_PW=test-only-password             # throwaway test password, never a real secret
pass() { echo "PASS: $*"; }
fail() { echo "FAIL: $*"; FAILED=1; }
note() { echo "  $*"; }
mask() { sed -e "s#$WORK#<work>#g" -e "s#$HERE#<spike>#g" -e "s#$ROOT#<repo>#g"; }
net_up() { docker network inspect $NET >/dev/null 2>&1 || docker network create $NET >/dev/null; }
# node <name> <image> [dockerd args...]: privileged dind daemon on $NET, data in volume <name>-data;
# it trusts the spike registry over plain HTTP. Waits until the daemon answers.
node() {
  local n=$1 img=$2; shift 2; net_up
  docker run -d --privileged --name "$n" --hostname "$n" --network $NET -e DOCKER_TLS_CERTDIR= ${NODE_ENV:+-e "$NODE_ENV"} \
    -v "$n-data:/var/lib/docker" "$img" --host=tcp://0.0.0.0:2375 --host=unix:///var/run/docker.sock \
    --tls=false --insecure-registry "$PFX-reg:5000" "$@" >/dev/null
  wait_node "$n"
}
wait_node() { local i; for i in $(seq 90); do docker exec "$1" docker version >/dev/null 2>&1 && return 0; sleep 1; done
  echo "node $1 did not start"; docker logs "$1" 2>&1 | tail -5; return 1; }
dx() { local n=$1; shift; docker exec "$n" docker "$@"; }                         # docker CLI on a node
dxi() { local n=$1; shift; docker exec -i "$n" docker "$@"; }
dapi() { docker exec "$1" wget -qO- "http://127.0.0.1:2375$2"; }                   # GET on a node's Engine API
# dpost <node> <path> [json]: POST on a node's Engine API; prints the HTTP status, body in $WORK/resp
dpost() {
  mkdir -p "$WORK"
  docker run --rm --network $NET -v "$WORK:/w" python:3.13-slim python3 -I -c '
import sys, urllib.request, urllib.error
url, body = sys.argv[1], (sys.argv[2].encode() if len(sys.argv) > 2 else None)
req = urllib.request.Request(url, data=body if body is not None else b"", method="POST",
                             headers={"Content-Type": "application/json"})
try:
    r = urllib.request.urlopen(req); code, data = r.status, r.read()
except urllib.error.HTTPError as e:
    code, data = e.code, e.read()
open("/w/resp", "wb").write(data); print(code)' "http://$1:2375$2" ${3:+"$3"}
}
# to_node <node> <image>...: copy images from this host into a node (no registry pull)
to_node() { local n=$1; shift; docker save "$@" | docker exec -i "$n" docker load -q >/dev/null; }
registry_up() { net_up; docker inspect "$PFX-reg" >/dev/null 2>&1 || docker run -d --name "$PFX-reg" --network $NET "$REG_IMG" >/dev/null; sleep 1; }
# restic_repo: a local repository in volume $PFX-repo, used through restic containers on this host
rr() { docker run --rm -i -e RESTIC_PASSWORD=$TEST_PW -e RESTIC_REPOSITORY=/repo -v "$PFX-repo:/repo" "$@"; }
restic() { rr "$RESTIC_IMG" --no-cache "$@"; }
repo_init() { docker volume create "$PFX-repo" >/dev/null; restic init >/dev/null 2>&1 || true; }
# restart_node <node>: stop and start the dind container (a node reboot: dockerd restarts on the same data)
restart_node() { docker restart -t 20 "$1" >/dev/null; wait_node "$1"; }
# Remove only $PFX-* containers, volumes and networks, plus the work dir.
cleanup() {
  local c
  c=$(docker ps -a --format '{{.Names}}' | grep "^$PFX-" || true); [ -n "$c" ] && docker rm -f -v $c >/dev/null 2>&1 || true
  c=$(docker volume ls -q | grep "^$PFX-" || true); [ -n "$c" ] && docker volume rm $c >/dev/null 2>&1 || true
  c=$(docker network ls --format '{{.Name}}' | grep "^$PFX-" || true); [ -n "$c" ] && docker network rm $c >/dev/null 2>&1 || true
  [ -d "$WORK" ] && docker run --rm -v "$ROOT/.cache:/c" $BB rm -rf "/c/$PFX-work" || true
}
# listeners <node>: listening TCP and bound UDP sockets of the node's own network namespace, read by
# an unprivileged container through the host's /proc mounted read-only (PID 1 = the node's init).
# Prints "tcp <ip>:<port>" / "udp <ip>:<port>" lines (IPv4 and IPv6, hex decoded).
listeners() {
  dx "$1" run --rm --network none --cap-drop ALL --cap-add DAC_READ_SEARCH --security-opt no-new-privileges \
    -v /:/host:ro $BB sh -c 'for f in tcp tcp6 udp udp6; do awk -v f=$f '"'"'NR>1 && ((f ~ /tcp/ && $4=="0A") || (f ~ /udp/ && $4=="07")) {print f, $2}'"'"' /host/proc/1/net/$f; done' |
    python3 -c '
import sys, ipaddress
for line in sys.stdin:
    f, a = line.split(); ip, port = a.split(":")
    b = bytes.fromhex(ip)
    b = b"".join(b[i:i+4][::-1] for i in range(0, len(b), 4))   # /proc/net is host-endian per 32-bit word
    print(f.rstrip("6"), f"{ipaddress.ip_address(b)}:{int(port, 16)}")' | sort -u
}
# ensure_nodes: node A (Engine 28.0.4) and node B (Engine 29.10.0) with busybox, started once per run
A=$PFX-a
B=$PFX-b
ensure_nodes() {
  docker inspect "$A" >/dev/null 2>&1 || { node "$A" "$DIND28"; to_node "$A" "$BB"; }
  docker inspect "$B" >/dev/null 2>&1 || { node "$B" "$DIND29"; to_node "$B" "$BB"; }
}
# errline <text>: the "Error response" part of a CLI error, IDs masked, first 200 characters
errline() { echo "$1" | grep -o 'Error.*' | sed 's/[0-9a-f]\{64\}/<id>/g' | head -1 | cut -c1-200 || true; }
q() { python3 -c 'import sys,urllib.parse;print(urllib.parse.quote(sys.argv[1],safe=""))' "$1"; }   # URL path escape
