#!/usr/bin/env bash
# K4: how local, NFS, CIFS and bind-backed volumes look in `docker volume inspect`, and how
# bind mounts look in `docker container inspect`. The NFS/CIFS servers are RFC 5737 addresses
# that do not exist: volumes are only created and inspected, never mounted (a mount could hang).
source "$(dirname "$0")/lib.sh"; FAILED=0; trap cleanup EXIT; cleanup
fresh fwprep-k4; B=$WORK/fwprep-k4; mkdir -p $B/dir; echo example > $B/file.txt
vi() { docker volume inspect "$1" | python3 -c '
import json,sys; v=json.load(sys.stdin)[0]; v.pop("CreatedAt",None); print("   ", json.dumps(v, sort_keys=True))' | mask; }
echo "== volumes"
docker volume create fwprep-k4-local >/dev/null && vi fwprep-k4-local
docker volume create -d local -o type=nfs -o o=addr=192.0.2.10,nfsvers=4,ro -o device=:/export/example fwprep-k4-nfs >/dev/null \
  && pass "NFS volume created with no reachable server" || fail "nfs create"
vi fwprep-k4-nfs
docker volume create -d local -o type=cifs -o o=addr=192.0.2.11,username=example,password=invented-placeholder \
  -o device=//192.0.2.11/share fwprep-k4-cifs >/dev/null && pass "CIFS volume created with no reachable server" || fail "cifs create"
vi fwprep-k4-cifs
docker volume inspect fwprep-k4-cifs --format '{{.Options.o}}' | grep -q password= \
  && note "NOTE: CIFS credentials passed in driver options are readable by anyone with volume inspect" || true
docker volume create -d local -o type=none -o o=bind -o device=$B/dir fwprep-k4-bindvol >/dev/null && vi fwprep-k4-bindvol
echo "   API GET /volumes/fwprep-k4-nfs keys: $(api /volumes/fwprep-k4-nfs | python3 -c 'import json,sys; print(sorted(json.load(sys.stdin)))')"
echo "== compose volume with driver_opts (labels added by Compose)"
cat > $B/compose.yaml <<'YAML'
services:
  holder:   # created, never started: the NFS mount is only attempted at start
    image: busybox:1.37
    volumes: [share:/s]
volumes:
  share:
    name: fwprep-k4-composenfs
    driver_opts: {type: nfs, o: "addr=192.0.2.10,ro", device: ":/export/example"}
YAML
dc $B -p fwprep-k4 create 2>&1 | tail -1 || true
docker volume inspect fwprep-k4-composenfs >/dev/null 2>&1 && vi fwprep-k4-composenfs || fail "compose create did not create the volume"
echo "== container mounts"
docker run -d --name fwprep-k4-c \
  -v $B/dir:/b-rw \
  -v $B/file.txt:/b-file.txt:ro \
  -v $B/auto-created:/b-auto \
  -v fwprep-k4-local:/named \
  -v fwprep-k4-bindvol:/bindvol \
  -v /anon \
  --mount type=bind,src=$B/dir,dst=/m-ro,readonly,bind-propagation=rslave \
  --mount type=tmpfs,dst=/tmpfs \
  $BB sleep 120 >/dev/null
echo "  HostConfig.Binds:"; docker inspect fwprep-k4-c --format '{{json .HostConfig.Binds}}' | python3 -c 'import json,sys; [print("   ",b) for b in json.load(sys.stdin)]' | mask
echo "  HostConfig.Mounts:"; docker inspect fwprep-k4-c --format '{{json .HostConfig.Mounts}}' | python3 -c 'import json,sys; [print("   ",json.dumps(m,sort_keys=True)) for m in json.load(sys.stdin)]' | mask
echo "  Mounts (top level):"; docker inspect fwprep-k4-c --format '{{json .Mounts}}' | python3 -c '
import json,sys
for m in sorted(json.load(sys.stdin), key=lambda m: m["Destination"]):
    if m.get("Type")=="volume" and len(m.get("Name",""))==64: m["Name"]="<64-hex anonymous>"; m["Source"]="<docker root>/volumes/<64-hex>/_data"
    print("   ", json.dumps(m, sort_keys=True))' | mask
[ -d $B/auto-created ] && pass "-v with missing host path: directory auto-created" || fail auto-create
docker run --rm --name fwprep-k4-miss --mount type=bind,src=$B/missing,dst=/x $BB true >/dev/null 2>&1 \
  && fail "--mount with missing source accepted" || pass "--mount type=bind with missing source refused"
ANON=$(docker inspect fwprep-k4-c --format '{{range .Mounts}}{{if eq .Destination "/anon"}}{{.Name}}{{end}}{{end}}')
docker rm -f -v fwprep-k4-c >/dev/null
docker volume inspect "$ANON" >/dev/null 2>&1 && { fail "anonymous volume left"; docker volume rm "$ANON" >/dev/null; } || pass "anonymous volume removed with rm -v"
dc $B -p fwprep-k4 down -v >/dev/null 2>&1 || true
exit $FAILED
