#!/usr/bin/env bash
# C1: rclone serve restic --append-only refuses delete and overwrite.
# E2: several restic repositories behind one rclone serve restic, selected by path.
source "$(dirname "$0")/lib.sh"
FAILED=0
net_up
docker rm -f fw-s0-rclone >/dev/null 2>&1 || true
docker volume rm fw-s0-dest >/dev/null 2>&1 || true
docker run -d --name fw-s0-rclone --network $NET -v fw-s0-dest:/dest $RCLONE_IMG \
  serve restic --append-only --addr :8080 /dest >/dev/null
sleep 2
R1=rest:http://fw-s0-rclone:8080/stack-a/
R2=rest:http://fw-s0-rclone:8080/stack-b/
restic_c $R1 init -q && pass "init repo stack-a" || fail "init stack-a"
restic_c $R2 init -q && pass "init repo stack-b (same server, other path)" || fail "init stack-b"
restic_c $R1 backup -q /etc/hostname >/dev/null && pass "backup into stack-a" || fail "backup stack-a"
restic_c $R2 backup -q /etc/os-release >/dev/null && pass "backup into stack-b" || fail "backup stack-b"
A=$(restic_c $R1 snapshots --json | python3 -c 'import sys,json;print(json.load(sys.stdin)[0]["id"])')
B=$(restic_c $R2 snapshots --json | python3 -c 'import sys,json;print(len(json.load(sys.stdin)))')
[ "$B" = 1 ] && pass "stack-b sees only its own snapshot" || fail "stack-b snapshot count $B"
# Delete through restic
if restic_c $R1 forget -q "$A" >/dev/null 2>&1; then
  N=$(restic_c $R1 snapshots --json | python3 -c 'import sys,json;print(len(json.load(sys.stdin)))')
  [ "$N" = 1 ] && pass "forget reported ok but snapshot still there" || fail "forget removed snapshot"
else pass "restic forget refused"; fi
# Raw HTTP: delete a snapshot file, overwrite a key file, delete a lock
CURL="docker run --rm --network $NET curlimages/curl:8.17.0 -s -o /dev/null -w %{http_code}"
code=$($CURL -X DELETE http://fw-s0-rclone:8080/stack-a/snapshots/$A); echo "DELETE snapshot -> $code"
[ "$code" -ge 400 ] && pass "raw DELETE snapshot refused ($code)" || fail "raw DELETE snapshot allowed ($code)"
KEY=$(docker run --rm -v fw-s0-dest:/dest busybox:1.37 ls /dest/stack-a/keys | head -1)
code=$($CURL -X POST --data-binary garbage http://fw-s0-rclone:8080/stack-a/keys/$KEY); echo "POST over existing key -> $code"
[ "$code" -ge 400 ] && pass "overwrite existing file refused ($code)" || fail "overwrite allowed ($code)"
code=$($CURL -X POST --data-binary x http://fw-s0-rclone:8080/stack-a/locks/0000000000000000000000000000000000000000000000000000000000000001); echo "POST lock -> $code"
code=$($CURL -X DELETE http://fw-s0-rclone:8080/stack-a/locks/0000000000000000000000000000000000000000000000000000000000000001); echo "DELETE lock -> $code"
[ "$code" -lt 300 ] && pass "lock delete allowed ($code)" || fail "lock delete refused ($code)"
restic_c $R1 check -q >/dev/null 2>&1 && pass "repo stack-a still consistent" || fail "check stack-a"
docker rm -f fw-s0-rclone >/dev/null
exit $FAILED
