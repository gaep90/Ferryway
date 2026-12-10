#!/usr/bin/env bash
# Run every stage 6 check; logs (host paths masked) go to out/. Needs Docker and the pinned
# images (restic/restic:0.20.0, rclone/rclone:1.76.1, busybox:1.37, docker:29.1-cli,
# python:3.13-alpine) and the Go toolchain image of ./dev (B5 builds journal/ with it).
set -uo pipefail
cd "$(dirname "$0")"; mkdir -p out
rc=0
for s in b1-stop-start-order.sh b2-health-wait.sh b3-restic-service-container.sh b4-single-logical-copy.sh \
         b5-journal-recovery.sh b6-downtime-limit.sh; do
  log=out/${s%%-*}.log
  echo "== $s"; timeout 900 ./$s > "$log" 2>&1 || rc=1; grep -E '^(PASS|FAIL)' "$log"
done
left=$( { docker ps -a --format '{{.Names}}'; docker volume ls -q; docker network ls --format '{{.Name}}'; } | grep '^fwprep5-s6-' || true)
[ -z "$left" ] && echo "PASS: no fwprep5-s6- resources left" || { echo "FAIL: left over: $left"; rc=1; }
exit $rc
