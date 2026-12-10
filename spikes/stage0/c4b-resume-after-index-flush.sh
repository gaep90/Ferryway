#!/usr/bin/env bash
# C4b: interrupted backup reuses data once restic has flushed an intermediate index
# (restic v0.20.0 internal/repository/index/index.go: indexMaxBlobs=50000, indexMaxAge=10m).
# 60000 small files force a flush by blob count; a big tail is interrupted.
source "$(dirname "$0")/lib.sh"; source "$(dirname "$0")/lib-rclone.sh"
FAILED=0; net_up; rclone_up
V=fw-s0-big; docker volume rm $V >/dev/null 2>&1 || true; docker volume create $V >/dev/null
docker run --rm -v $V:/v alpine:3.22 sh -c 'mkdir /v/a /v/z && cd /v/a && head -c 122880000 /dev/urandom | split -b 2048 -a 5 - s && cd /v/z && for i in 1 2 3 4 5 6; do head -c 50000000 /dev/urandom > f$i; done; ls /v/a | wc -l'
REPO=rest:http://fw-s0-rclone:8080/big/
restic_c $REPO init -q
docker run -d --name fw-s0-bk --network $NET -v $V:/data:ro -e RESTIC_PASSWORD=$TEST_PW -e RESTIC_REPOSITORY=$REPO \
  $RESTIC_IMG backup --limit-upload 10240 -q /data >/dev/null
# wait until an index file exists and the big files are uploading, then kill hard (like a crash)
for i in $(seq 1 120); do n=$(docker run --rm -v fw-s0-dest:/d busybox:1.37 sh -c 'ls /d/big/index 2>/dev/null | wc -l'); [ "$n" -gt 0 ] && break; sleep 2; done
echo "index files before kill: $n"; sleep 8
docker kill fw-s0-bk >/dev/null; docker rm -f fw-s0-bk >/dev/null 2>&1 || true
UP=$(docker run --rm -v fw-s0-dest:/d busybox:1.37 du -sm /d/big/data | cut -f1); echo "MiB in repo after kill: $UP"
OUT=$(RESTIC_DOCKER_ARGS="-v $V:/data:ro" restic_c $REPO backup --json /data | tail -1)
ADDED=$(echo "$OUT" | python3 -c 'import sys,json;d=json.load(sys.stdin);print(d["data_added_packed"]//1048576)')
echo "second run added MiB: $ADDED of ~403"
[ "$ADDED" -lt 380 ] && pass "second run reused data covered by the flushed index" || fail "no reuse"
restic_c $REPO unlock --remove-all -q && pass "lock of killed run removed by unlock --remove-all (allowed in append-only)" || fail "unlock"
restic_c $REPO check -q >/dev/null 2>&1 && pass "repo consistent" || fail "check"
docker volume rm $V >/dev/null; rclone_down; exit $FAILED
