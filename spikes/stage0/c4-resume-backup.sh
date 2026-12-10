#!/usr/bin/env bash
# C4: an interrupted backup, run again, reuses the data already uploaded.
source "$(dirname "$0")/lib.sh"; source "$(dirname "$0")/lib-rclone.sh"
FAILED=0; net_up; rclone_up
V=fw-s0-big; docker volume rm $V >/dev/null 2>&1 || true; docker volume create $V >/dev/null
docker run --rm -v $V:/v alpine:3.22 sh -c 'for i in 1 2 3 4 5 6 7 8; do head -c 50000000 /dev/urandom > /v/f$i; done'
REPO=rest:http://fw-s0-rclone:8080/big/
restic_c $REPO init -q
# Slow upload (20 MiB/s) so the run can be killed halfway.
docker run -d --name fw-s0-bk --network $NET -v $V:/data:ro -e RESTIC_PASSWORD=$TEST_PW -e RESTIC_REPOSITORY=$REPO \
  $RESTIC_IMG backup --limit-upload 20480 -q /data >/dev/null
sleep 12; docker kill -s INT fw-s0-bk >/dev/null; sleep 16; docker rm -f fw-s0-bk >/dev/null 2>&1 || true
UP=$(docker run --rm -v fw-s0-dest:/d busybox:1.37 du -sm /d/big/data | cut -f1); echo "MiB in repo after interrupt: $UP"
OUT=$(RESTIC_DOCKER_ARGS="-v $V:/data:ro" restic_c $REPO backup --json /data | tail -1)
ADDED=$(echo "$OUT" | python3 -c 'import sys,json;d=json.load(sys.stdin);print(d["data_added_packed"]//1048576)')
echo "second run added MiB: $ADDED of ~381"
[ "$UP" -gt 50 ] && [ "$ADDED" -lt 300 ] && pass "second run reused uploaded data" || fail "no reuse (repo $UP MiB, added $ADDED MiB)"
restic_c $REPO check -q >/dev/null 2>&1 && pass "repo consistent" || fail "check"
docker volume rm $V >/dev/null; rclone_down; exit $FAILED
