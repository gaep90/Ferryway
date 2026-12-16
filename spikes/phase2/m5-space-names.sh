#!/usr/bin/env bash
# M5 - arrival checks read by an unprivileged probe (host / read-only at /host, no network):
# free space per filesystem, size of what will be written, bind folders, names, architecture;
# and Compose adopting a pre-created volume that carries an extra Ferryway label.
source "$(dirname "$0")/lib.sh"; FAILED=0
ensure_nodes
PROBE=(run --rm --network none --cap-drop ALL --cap-add DAC_READ_SEARCH --security-opt no-new-privileges -v /:/host:ro)
for N in $A $B; do
  echo "== $N ($(dx $N version --format '{{.Server.Version}}'))"
  dx $N rm -f -v n-app >/dev/null 2>&1 || true; dx $N volume rm -f data-vol empty-vol >/dev/null 2>&1 || true
  dx $N volume create data-vol >/dev/null; dx $N volume create empty-vol >/dev/null
  dx $N run --rm -v data-vol:/d $BB sh -c 'head -c 5000000 /dev/urandom > /d/a; dd if=/dev/zero of=/d/sparse bs=1 count=1 seek=20000000 2>/dev/null; mkdir -p /d/sub; echo x > /d/sub/b'
  docker exec $N mkdir -p /srv/example-app/data /srv/example-app/empty
  dx $N run --rm -v /srv/example-app/data:/b $BB sh -c 'head -c 1000000 /dev/urandom > /b/f'
  df=$(dapi $N '/v1.48/system/df?type=volume' | python3 -I -c 'import json,sys; d=json.load(sys.stdin); print([v["UsageData"]["Size"] for v in d["Volumes"] if v["Name"]=="data-vol"][0], "images" in d and d["Images"] is not None)')
  note "GET /system/df?type=volume: data-vol UsageData.Size $(echo $df | cut -d' ' -f1); images computed too: $(echo $df | cut -d' ' -f2)"
  out=$(dx $N "${PROBE[@]}" -v data-vol:/p/0:ro -v empty-vol:/p/1:ro $BB sh -c '
    echo "apparent $(find /p/0 -type f -exec stat -c %s {} + | awk "{s+=\$1} END{print s}") du_kib $(du -sk /p/0 | cut -f1)"
    for p in /var/lib/docker /srv/example-app/data /srv/example-app/new/sub; do q=/host$p; while [ ! -e $q ]; do q=$(dirname $q); done
      echo "fs $p nearest=${q#/host} dev=$(stat -c %d $q) avail=$(stat -f -c "%a %S" $q | awk "{print \$1*\$2}")"; done
    for p in /srv/example-app/data /srv/example-app/empty /srv/example-app/new; do
      if [ -d /host$p ]; then echo "bind $p exists entries=$(ls -A /host$p | wc -l)"; else echo "bind $p missing"; fi; done
    echo "vol data-vol entries=$(ls -A /p/0 | wc -l) empty-vol entries=$(ls -A /p/1 | wc -l)"')
  echo "$out" | while read -r l; do note "probe: $l"; done
  [ "$(echo "$out" | awk '/^apparent/{print $2}')" = "$(echo $df | cut -d' ' -f1)" ] && pass "$N: /system/df size = sum of st_size (apparent; the sparse file counts in full)" || fail "$N: sizes differ"
  echo "$out" | grep -q "fs /srv/example-app/new/sub nearest=/srv/example-app " && pass "$N: free space of a missing bind path read on its nearest existing parent" || fail "$N: nearest parent"
  echo "$out" | grep -q "bind /srv/example-app/data exists entries=1" && echo "$out" | grep -q "bind /srv/example-app/empty exists entries=0" && pass "$N: bind folder existing and non-empty vs empty told apart" || fail "$N: bind probe"
  echo "$out" | grep -q "data-vol entries=3 empty-vol entries=0" && pass "$N: non-empty vs empty volume told apart (read-only mount)" || fail "$N: volume probe"
  info=$(dapi $N /v1.48/info | python3 -I -c 'import json,sys; d=json.load(sys.stdin); print(d["Architecture"], d["OSType"], d["DockerRootDir"])')
  note "GET /info: Architecture OSType DockerRootDir = $info; image Architecture = $(dx $N inspect busybox:1.37 --format '{{.Architecture}}')"
  [ "${info%% *}" = x86_64 ] && pass "$N: /info Architecture is the uname value (x86_64), images use GOARCH (amd64): map before comparing" || fail "$N arch"
  dx $N run -d --name n-app --label com.docker.compose.project=example --label com.docker.compose.service=app $BB sleep 1d >/dev/null
  [ "$(dapi $N "/v1.48/containers/json?all=1&filters=$(q '{"label":["com.docker.compose.project=example"]}')" | python3 -I -c 'import json,sys; print(len(json.load(sys.stdin)))')" = 1 ] \
    && pass "$N: project name in use found by label filter (all=1)" || fail "$N project filter"
  dx $N rm -f n-app >/dev/null; dx $N volume rm data-vol empty-vol >/dev/null
done
echo "== Compose adopts a pre-created volume with Compose labels plus a Ferryway label (B, compose plugin of the dind image)"
note "compose: $(dx $B compose version)"
docker exec $B mkdir -p /proj/example
printf 'services:\n  app:\n    image: busybox:1.37\n    command: ["sleep","1d"]\n    volumes: ["data:/d"]\nvolumes:\n  data: {}\n' | docker exec -i $B tee /proj/example/compose.yaml >/dev/null
dx $B volume rm -f example_data >/dev/null 2>&1 || true
dx $B volume create --label com.docker.compose.project=example --label com.docker.compose.volume=data --label io.ferryway.migration=m-example example_data >/dev/null
dx $B run --rm -v example_data:/d $BB sh -c 'echo kept > /d/marker'
dx $B volume rm -f stray-data >/dev/null 2>&1 || true
dx $B volume create --label com.docker.compose.project=example --label com.docker.compose.volume=data stray-data >/dev/null   # project labels, other name
up=$(docker exec -w /proj/example $B docker compose -p example up -d 2>&1)
echo "$up" | grep -i warn | grep -qF 'volume \"example_data\"' && fail "Compose warned about example_data" || pass "Compose up: no warning about the pre-created example_data"
echo "$up" | grep -i warn | grep -qF 'volume \"stray-data\"' && pass "Compose warns about a volume with the project labels but another name: $(echo "$up" | grep -i warn | grep -o 'carries the compose label[^;]*' | head -1)" || fail "no warning about stray-data"
[ "$(dx $B run --rm -v example_data:/d $BB cat /d/marker)" = kept ] && pass "data kept, labels after up: $(dx $B volume inspect example_data --format '{{json .Labels}}')" || fail "data lost"
docker exec -w /proj/example $B docker compose -p example down >/dev/null 2>&1
dx $B volume rm example_data stray-data >/dev/null
exit $FAILED
