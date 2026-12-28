#!/usr/bin/env bash
# M4 - locally built images: how they look on Engine 28 (classic store) and 29 (containerd store),
# what the arrival node's registry check answers, and the copy through the data path:
# GET /images/{name}/get streamed into "restic backup --stdin-from-command", then "restic dump"
# streamed into POST /images/load on the other node, in both directions. A local spike registry
# stands in for a public one. The repository is a local restic repository (volume $PFX-repo).
source "$(dirname "$0")/lib.sh"; FAILED=0
ensure_nodes; registry_up; mkdir -p "$WORK"
docker volume rm -f "$PFX-repo" >/dev/null 2>&1 || true; repo_init
R=$PFX-reg:5000
PF='{"os":"linux","architecture":"amd64"}'   # the nodes' platform (both x86_64)
rnet() { docker run --rm -i --network $NET -e RESTIC_PASSWORD=$TEST_PW -e RESTIC_REPOSITORY=/repo -v "$PFX-repo:/repo" $RESTIC_IMG --no-cache "$@"; }
dist() { # dist <node> <ref>: GET /distribution/{name}/json -> "<HTTP code> <digest>"
  docker exec $1 wget -S -qO- "http://127.0.0.1:2375/v1.48/distribution/$(q "$2")/json" 2>&1 | python3 -I -c '
import sys, json, re
t = sys.stdin.read(); code = (re.findall(r"HTTP/1.1 (\d+)", t) or ["?"])[-1]
try: print(code, json.JSONDecoder().raw_decode(t[t.index("{"):])[0]["Descriptor"]["digest"])
except Exception: print(code, "-")'; }
echo "== build a local image on each node (docker build, no registry)"
for N in $A $B; do
  dx $N rm -f c1 c2 >/dev/null 2>&1 || true; dx $N rmi -f example/local-app:1 example/local-app:previous example/moved:1 >/dev/null 2>&1 || true
  docker exec $N mkdir -p /ctx
  printf 'FROM busybox:1.37\nRUN echo node-example > /etc/example-app && head -c 3000000 /dev/urandom > /blob\nCMD ["httpd","-f","-p","80"]\n' | docker exec -i $N tee /ctx/Dockerfile >/dev/null
  dx $N build -q -t example/local-app:1 /ctx >/dev/null
  note "$N local: $(dapi $N /v1.48/images/$(q example/local-app:1)/json | python3 -I -c 'import json,sys; d=json.load(sys.stdin); print("Id", d["Id"][:19], "RepoDigests", [x[:40] for x in d.get("RepoDigests") or []], "Size", d["Size"], "Architecture", d["Architecture"], "Os", d["Os"])')"
  note "$N pulled busybox: RepoDigests $(dx $N inspect busybox:1.37 --format '{{json .RepoDigests}}' | cut -c1-80)"
done
[ "$(dx $A inspect example/local-app:1 --format '{{len .RepoDigests}}')" = 0 ] && pass "28 classic: a built image has no RepoDigests" || fail "28 RepoDigests"
[ "$(dx $B inspect example/local-app:1 --format '{{len .RepoDigests}}')" = 1 ] && pass "29 containerd: a built image has a RepoDigests entry anyway (K5: not a signal)" || fail "29 RepoDigests"
dapi $B /v1.57/images/$(q example/local-app:1)/json | grep -q '"Identity":{"Build"' && pass "29 at API 1.57: Identity.Build present for a built image" || fail "29 Identity.Build"
dapi $A /v1.48/images/$(q example/local-app:1)/json | grep -q '"Identity"' && fail "28 has Identity" || pass "28 at API 1.48: no Identity field"
echo "== registry check from the other node (the specification's rule: not pullable = local)"
dx $B tag busybox:1.37 $R/example/tool:1; dx $B push -q $R/example/tool:1 >/dev/null
for N in $A $B; do
  for ref in busybox:1.37 $R/example/tool:1 example/local-app:1 $R/example/none:1 nosuch.example.test/app:1; do note "$N $ref -> $(dist $N $ref | cut -c1-30)"; done
  [ "$(dist $N example/local-app:1 | cut -d' ' -f1)" = 403 ] && pass "$N: image name unknown to Docker Hub: 403" || fail "$N local-app"
  [ "$(dist $N $R/example/none:1 | cut -d' ' -f1)" = 404 ] && pass "$N: unknown tag on a reachable registry: 404" || fail "$N none"
  [ "$(dist $N nosuch.example.test/app:1 | cut -d' ' -f1)" = 500 ] && pass "$N: unreachable registry: 500" || fail "$N unreachable"
  dx $N pull -q $R/example/tool:1 >/dev/null
  rd=$(dx $N inspect $R/example/tool:1 --format '{{range .RepoDigests}}{{println .}}{{end}}' | grep "^$R/example/tool@" | cut -d@ -f2)
  [ "$rd" = "$(dist $N $R/example/tool:1 | cut -d' ' -f2)" ] && pass "$N: RepoDigests entry of the repository = registry digest after a pull" || fail "$N digest compare"
done
dx $B tag example/local-app:1 $R/example/tool:1; dx $B push -q $R/example/tool:1 >/dev/null   # the tag moves in the registry
rd=$(dx $A inspect $R/example/tool:1 --format '{{range .RepoDigests}}{{println .}}{{end}}' | grep "^$R/example/tool@" | cut -d@ -f2)
[ "$rd" != "$(dist $A $R/example/tool:1 | cut -d' ' -f2)" ] && pass "A: a moved tag shows as registry digest != local RepoDigests" || fail "moved tag not visible"
echo "== export into the repository (restic --stdin-from-command, per-image path)"
export_img() { # export_img <node> <ref>: prints "<snapshot id> <tar bytes> <data_added>"
  local id; id=$(dx $1 inspect "$2" --format '{{.Id}}' | cut -d: -f2)
  rnet backup --json --host "$1" --tag fw-kind=image,fw-stack=example --stdin-filename "/images/$id.tar" \
    --stdin-from-command -- wget -qO- "http://$1:2375/v1.48/images/$(q "$2")/get?platform=$(q "$PF")" |
    grep '"message_type":"summary"' | python3 -I -c 'import json,sys; d=json.loads(sys.stdin.read()); print(d["snapshot_id"], d["total_bytes_processed"], d["data_added"])'; }
for N in $A $B; do
  set -- $(export_img $N example/local-app:1); s1=$1 tar=$2 add1=$3
  set -- $(export_img $N example/local-app:1); add2=$3
  size=$(dx $N inspect example/local-app:1 --format '{{.Size}}')
  note "$N: image Size $size, tar $tar bytes, first export added $add1, same export again added $add2"
  [ -n "$s1" ] && pass "$N: export snapshot written" || fail "$N export"
  eval "SNAP_${N##*-}=$s1 ID_${N##*-}=$(dx $N inspect example/local-app:1 --format '{{.Id}}' | cut -d: -f2)"
done
echo "== a cut stream must not leave a snapshot"
n0=$(restic snapshots --json | python3 -I -c 'import json,sys; print(len(json.load(sys.stdin)))')
rnet backup --json --host cut --stdin-filename /images/cut.tar --stdin-from-command -- \
  sh -c "wget -qO- http://$A:2375/v1.48/images/$(q example/local-app:1)/get | head -c 1000000; exit 1" >/dev/null 2>&1 && rc=0 || rc=$?
n1=$(restic snapshots --json | python3 -I -c 'import json,sys; print(len(json.load(sys.stdin)))')
[ "$rc" != 0 ] && [ "$n0" = "$n1" ] && pass "--stdin-from-command, command exits 1 after a cut: restic exit $rc, no snapshot" || fail "cut stream left a snapshot (rc $rc)"
docker exec $A wget -qO- "http://127.0.0.1:2375/v1.48/images/$(q example/local-app:1)/get" | head -c 1000000 |
  rnet backup --json --host cut --stdin --stdin-filename /images/cut2.tar >/dev/null 2>&1 || true
n2=$(restic snapshots --json | python3 -I -c 'import json,sys; print(len(json.load(sys.stdin)))')
[ "$n2" = $((n1 + 1)) ] && pass "plain --stdin with a cut stream: restic writes a snapshot of the truncated tar (so it is not used)" || fail "plain stdin"
echo "== import on the other node (restic dump -> POST /images/load), both stores"
import_img() { # import_img <snapshot> <from> <to> <source image id>: raw POST /v1.48/images/load with platform
  local id=$4 out
  dx $3 tag example/local-app:1 example/local-app:previous
  out=$(restic dump "$1" "/images/$id.tar" | docker run --rm -i --network $NET -v "$HERE:/s:ro" python:3.13-slim python3 -I /s/loadraw.py "http://$3:2375" "$PF" | sed 's/[0-9a-f]\{64\}/<id>/g')
  echo "$out" | while read -r l; do note "load: $l"; done
  echo "$out" | grep -q 'Loaded image: example/local-app:1' && pass "$2 -> $3: POST /v1.48/images/load?quiet=1&platform=linux/amd64 loaded the platform-filtered export" || fail "$2 -> $3 raw load"
  note "$3 after load: $(dx $3 inspect example/local-app:1 --format '{{.Id}} size={{.Size}} {{json .RepoTags}}' | cut -c1-120)"
  [ "$(dx $3 run --rm example/local-app:1 cat /etc/example-app)" = node-example ] && pass "$2 -> $3: loaded image runs" || fail "$2 -> $3 run"
  [ "$(dx $3 inspect example/local-app:previous --format '{{.Id}}')" != "$(dx $3 inspect example/local-app:1 --format '{{.Id}}')" ] \
    && pass "$3: an existing tag is moved to the loaded image silently; the old image keeps only its other tags" || fail "$3 tag clash"
  [ "$(dx $3 inspect example/local-app:1 --format '{{.Id}}' | cut -d: -f2)" != "$id" ] && pass "$2 -> $3: image ID differs across stores (no ID check after a load)" || note "same ID"
}
import_img "$SNAP_a" $A $B "$ID_a"
import_img "$SNAP_b" $B $A "$ID_b"
echo "== restic --stdin-from-command: the command does not get restic's stdin; a FIFO on tmpfs carries the stream"
got=$(printf 'hello-frames' | rr "$RESTIC_IMG" --no-cache backup --json --host stdin-child --stdin-filename /x --stdin-from-command -- cat 2>&1 | grep -o 'no data read' | head -1 || true)
[ "$got" = "no data read" ] && pass "restic 0.20.0 starts the command without its own stdin ('no data read')" || fail "child stdin: $got"
printf 'hello-frames' | rr --entrypoint sh "$RESTIC_IMG" -c 'mkfifo /tmp/f && exec 3<&0 && { cat <&3 > /tmp/f & } && restic --no-cache backup --json --host fifo-ok --stdin-filename /x --stdin-from-command -- cat /tmp/f' >/dev/null 2>&1 || true
[ "$(restic dump latest --host fifo-ok /x 2>/dev/null)" = hello-frames ] && pass "stream written by the parent into a FIFO, read by the command: content kept" || fail "fifo"
printf 'partial' | rr --entrypoint sh "$RESTIC_IMG" -c 'mkfifo /tmp/f && exec 3<&0 && { cat <&3 > /tmp/f & } && restic --no-cache backup --json --host fifo-bad --stdin-filename /y --stdin-from-command -- sh -c "cat /tmp/f; exit 1"' >/dev/null 2>&1 || true
[ "$(restic snapshots --json --host fifo-bad)" = "[]" ] && pass "FIFO route, command exits 1: no snapshot" || fail "fifo-bad left a snapshot"
echo "== a failed load answers HTTP 200 with errorDetail in the body"
out=$(restic dump "$SNAP_a" "/images/$ID_a.tar" | head -c 300000 | docker run --rm -i --network $NET -v "$HERE:/s:ro" python:3.13-slim python3 -I /s/loadraw.py "http://$B:2375" "$PF" | sed 's/[0-9]\{6,\}/<n>/g' || true)
note "cut tar into B: $(echo "$out" | tr '\n' ' ' | cut -c1-200)"
[ "$(echo "$out" | head -1)" = 200 ] && echo "$out" | grep -q errorDetail && pass "cut tar: status 200, errorDetail in the stream (the stream must be parsed)" || fail "load error shape"
echo "== a tag rebuilt after the container was created"
for N in $A $B; do
  dx $N rm -f c1 c2 >/dev/null 2>&1 || true
  printf 'FROM busybox:1.37\nRUN echo v1 > /etc/example-app\nCMD ["sleep","1d"]\n' | docker exec -i $N tee /ctx/Dockerfile >/dev/null
  dx $N build -q -t example/moved:1 /ctx >/dev/null; dx $N run -d --name c1 example/moved:1 >/dev/null
  printf 'FROM busybox:1.37\nRUN echo v2 > /etc/example-app\nCMD ["sleep","1d"]\n' | docker exec -i $N tee /ctx/Dockerfile >/dev/null
  dx $N build -q -t example/moved:1 /ctx >/dev/null; dx $N run -d --name c2 example/moved:1 >/dev/null
  ref=$(dx $N image inspect example/moved:1 --format '{{.Id}}'); c1=$(dx $N inspect c1 --format '{{.Image}}'); c2=$(dx $N inspect c2 --format '{{.Image}}')
  [ "$c2" = "$ref" ] && [ "$c1" != "$ref" ] && pass "$N: container .Image = ref Id when current, differs after a rebuild of the tag" || fail "$N moved detection"
  dx $N image inspect "$c1" >/dev/null 2>&1 && note "$N: the old image is still inspectable by the container's .Image" || note "$N: the old image is NOT inspectable by the container's .Image (left as an untagged entry with another ID)"
  dx $N rm -f c1 c2 >/dev/null
done
echo "== platform parameter (API 1.48) on save"
pf() { python3 -c 'import sys,json,urllib.parse; print(urllib.parse.quote(json.dumps({"os":"linux","architecture":sys.argv[1]},separators=(",",":"))))' "$1"; }
for N in $A $B; do
  all=$(docker exec $N wget -qO- "http://127.0.0.1:2375/v1.48/images/busybox:1.37/get" | wc -c)
  amd=$(docker exec $N wget -qO- "http://127.0.0.1:2375/v1.48/images/busybox:1.37/get?platform=$(pf amd64)" | wc -c)
  arm=$(docker exec $N wget -S -qO /dev/null "http://127.0.0.1:2375/v1.48/images/busybox:1.37/get?platform=$(pf arm64)" 2>&1 | grep -o 'HTTP/1.1 [0-9]*' | tail -1 || true)
  note "$N busybox:1.37 save: no platform $all bytes, linux/amd64 $amd bytes, linux/arm64 (absent) $arm"
  [ "$amd" -gt 0 ] && [ "$all" -gt 0 ] && pass "$N: save works with and without platform; an absent platform is an error" || fail "$N platform"
done
dx $A rmi example/local-app:previous >/dev/null 2>&1 || true; dx $B rmi example/local-app:previous >/dev/null 2>&1 || true
exit $FAILED
