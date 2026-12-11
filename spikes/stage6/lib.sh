#!/usr/bin/env bash
# Shared helpers for stage 6 checks (backup mechanics). All names and values are invented test data.
# Every Docker object created here is named "fwprep5-s6-*"; cleanup removes only those names.
# No host port is published, no image is built, the Docker daemon is never restarted.
set -euo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../.." && pwd)
WORK=$HERE/.work                       # throwaway files, removed by cleanup
PFX=fwprep5-s6
NET=$PFX-net
BB=busybox:1.37
RESTIC_IMG=restic/restic:0.20.0
RCLONE_IMG=rclone/rclone:1.76.1
CLI_IMG=docker:29.1-cli                # Compose CLI as an agent would run it (stage 4, K1)
TEST_PW=test-only-password             # throwaway test password, never a real secret
SOCK=/var/run/docker.sock
pass() { echo "PASS: $*"; }
fail() { echo "FAIL: $*"; FAILED=1; }
note() { echo "  $*"; }
mask() { sed -e "s#$WORK#<work>#g" -e "s#$HERE#<spike>#g" -e "s#$ROOT#<repo>#g"; }   # never print host paths
now_ms() { date +%s%3N; }
api() { curl -s --unix-socket $SOCK "http://localhost$1"; }                     # GET on the Engine API
api_post() { # api_post <path> [json body] -> prints "HTTP <code>" and keeps the body in $WORK/resp
  mkdir -p "$WORK"
  local code
  if [ -n "${2:-}" ]; then
    code=$(curl -s -o "$WORK/resp" -w '%{http_code}' --unix-socket $SOCK -X POST -H 'Content-Type: application/json' -d "$2" "http://localhost$1")
  else
    code=$(curl -s -o "$WORK/resp" -w '%{http_code}' --unix-socket $SOCK -X POST "http://localhost$1")
  fi
  echo "$code"
}
st() { docker inspect "$1" --format '{{.State.Status}}'; }
net_up() { docker network inspect $NET >/dev/null 2>&1 || docker network create $NET >/dev/null; }
# dc <dir> <compose args...>: Compose CLI from the pinned image, socket and $WORK mounted at the
# same absolute path (labels then carry host paths, as with a host-installed Compose).
dc() {
  local d=$1; shift; mkdir -p "$WORK"
  docker run --rm --name "$PFX-cli-$$-$RANDOM" -v $SOCK:$SOCK -v "$WORK:$WORK" -w "$d" "$CLI_IMG" docker compose "$@"
}
# fresh <name> [template]: new work dir, copied from compose/<template> when given
fresh() { mkdir -p "$WORK"; rm -rf "${WORK:?}/$1"; if [ -n "${2:-}" ]; then cp -r "$HERE/compose/$2" "$WORK/$1"; else mkdir -p "$WORK/$1"; fi; }

# ---- repository: rclone serve restic, append-only for the "node", full access for the "central"
# Both serve the same volume, as the central will (stage 5). Only reachable on $NET.
repo_up() {
  net_up
  docker volume create $PFX-dest >/dev/null
  docker rm -f $PFX-rclone-node $PFX-rclone-central >/dev/null 2>&1 || true
  docker run -d --name $PFX-rclone-node --network $NET -v $PFX-dest:/dest $RCLONE_IMG \
    serve restic --append-only --addr :8080 /dest >/dev/null
  docker run -d --name $PFX-rclone-central --network $NET -v $PFX-dest:/dest $RCLONE_IMG \
    serve restic --addr :8080 /dest >/dev/null
  sleep 2
}
NODE_REPO() { echo "rest:http://$PFX-rclone-node:8080/$1/"; }
CENTRAL_REPO() { echo "rest:http://$PFX-rclone-central:8080/$1/"; }
# central_restic <repo-name> <restic args...>: restic as the central runs it (full access)
central_restic() {
  local r=$1; shift
  docker run --rm -i --name "$PFX-central-$$-$RANDOM" --network $NET ${CENTRAL_ARGS:-} \
    -e RESTIC_PASSWORD=$TEST_PW -e RESTIC_REPOSITORY="$(CENTRAL_REPO "$r")" -e RESTIC_CACHE_DIR=/tmp/cache \
    $RESTIC_IMG "$@"
}
# Service-container stand-in (stage 0, E1): read-only root, secrets on stdin into a tmpfs,
# "exec" so restic is PID 1 and receives the signals Docker sends.
SVC_HELPER='IFS= read -r RESTIC_PASSWORD; export RESTIC_PASSWORD; exec restic "$@"'
# svc_run <name> <repo-name> <extra docker args (string)> -- <restic args...>
# Runs in the foreground; stdout = restic stdout. Container is kept (removed by svc_rm) so
# the exit code and inspect data can be read.
svc_run() {
  local name=$1 repo=$2 extra=$3; shift 4
  printf '%s\n' "$TEST_PW" | docker run -i --name "$name" --network $NET --read-only \
    --tmpfs /run/fw:mode=0700,size=1m --tmpfs /tmp:size=256m \
    -e RESTIC_REPOSITORY="$(NODE_REPO "$repo")" -e RESTIC_CACHE_DIR=/tmp/cache \
    $extra --entrypoint sh $RESTIC_IMG -c "$SVC_HELPER" sh "$@"
}
svc_rm() { docker rm -f "$@" >/dev/null 2>&1 || true; }
exit_code() { docker inspect "$1" --format '{{.State.ExitCode}}'; }
# json_lines <file> <python expr over list "L" of parsed JSON lines>
pyj() { python3 -c "import json,sys
L=[]
for line in open(sys.argv[1]):
    line=line.strip()
    if line.startswith('{'):
        try: L.append(json.loads(line))
        except Exception: pass
$2" "$1"; }
# Make a volume filled by a busybox shell script.
vol_fill() { # vol_fill <volume> <sh script run in /v>
  docker volume create "$1" >/dev/null
  docker run --rm --name "$PFX-fill-$$-$RANDOM" -v "$1":/v -w /v $BB sh -c "$2"
}
# Remove only fwprep5-s6-* containers, volumes, networks, plus the work dir.
cleanup() {
  local c
  c=$(docker ps -a --format '{{.Names}}' | grep "^$PFX-" || true)
  [ -n "$c" ] && docker rm -f -v $c >/dev/null 2>&1 || true
  c=$(docker volume ls -q | grep "^$PFX-" || true); [ -n "$c" ] && docker volume rm $c >/dev/null 2>&1 || true
  c=$(docker network ls --format '{{.Name}}' | grep "^$PFX-" || true); [ -n "$c" ] && docker network rm $c >/dev/null 2>&1 || true
  # files written by containers may be root-owned: delete from inside a container
  [ -d "$WORK" ] && docker run --rm --name "$PFX-rm-$$" -v "$HERE:/h" $BB rm -rf /h/.work || true
}
# dev_go <shell command>: run a command in the pinned Go toolchain container of ./dev (its go_
# helper, with the same image, caches and flags). ./dev has no command for modules outside
# agent/ and tools/recover, so the helper is sourced; nothing in ./dev is changed.
dev_go() { DEV_GO_CMD=$1 bash -c 'set -- help; source "$0" >/dev/null; go_ "$DEV_GO_CMD"' "$ROOT/dev"; }
# svc_create <name> <repo-name> <caps-to-add, comma list or ""> <mount spec ...> -- <restic args...>
# Creates the service container through the Engine API, as the agent will: HostConfig.Mounts
# (no CSV or colon parsing), read-only mounts at stable paths, read-only root, all capabilities
# dropped except the ones listed. Mount spec: "vol:<volume name>" -> /data/volumes/<name>,
# "bind:<host path>" -> /data/binds<host path>. Start it with svc_start (password on stdin).
svc_create() {
  local name=$1 repo=$2 caps=$3; shift 3
  local mounts=()
  while [ "$1" != "--" ]; do mounts+=("$1"); shift; done; shift
  local body
  body=$(python3 - "$name" "$(NODE_REPO "$repo")" "$NET" "$RESTIC_IMG" "$caps" "$SVC_HELPER" "${#mounts[@]}" "${mounts[@]}" "$@" <<'PY'
import json, sys
a = sys.argv[1:]
name, repo, net, img, caps, helper, n = a[:7]
n = int(n); specs = a[7:7 + n]; args = a[7 + n:]
mounts = []
for s in specs:
    kind, _, src = s.partition(":")
    if kind == "vol":
        mounts.append({"Type": "volume", "Source": src, "Target": "/data/volumes/" + src, "ReadOnly": True})
    else:
        mounts.append({"Type": "bind", "Source": src, "Target": "/data/binds" + src, "ReadOnly": True})
print(json.dumps({
    "Image": img, "Entrypoint": ["sh", "-c", helper, "sh"], "Cmd": args,
    "Env": ["RESTIC_REPOSITORY=" + repo, "RESTIC_CACHE_DIR=/tmp/cache"],
    "OpenStdin": True, "StdinOnce": True, "AttachStdin": True, "AttachStdout": True, "AttachStderr": True,
    "Labels": {"fwprep5.check": "stage6"},
    "HostConfig": {"Mounts": mounts, "ReadonlyRootfs": True, "NetworkMode": net,
                   "Tmpfs": {"/run/fw": "mode=0700,size=1m", "/tmp": "size=256m"},
                   "CapDrop": ["ALL"], "CapAdd": [c for c in caps.split(",") if c],
                   "SecurityOpt": ["no-new-privileges"]},
}))
PY
)
  local code; code=$(api_post "/containers/create?name=$name" "$body")
  [ "$code" = 201 ] || { echo "create $name: HTTP $code $(cat "$WORK/resp")" | mask; return 1; }
}
# svc_start <name>: start attached, password on stdin; restic stdout to stdout, stderr to stderr
svc_start() { printf '%s\n' "$TEST_PW" | docker start -a -i "$1"; }
