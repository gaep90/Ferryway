#!/usr/bin/env bash
# Run every stage 5 check; logs (host paths masked) go to out/. Needs Docker and network
# access for the pinned images and the Alpine packages (see lib.sh). Light: about 1 GB of
# random test data on named volumes, removed at the end.
set -uo pipefail
cd "$(dirname "$0")"; mkdir -p out
source ./lib.sh; set +e
rc=0
cleanup
export FW_KEEP=1   # keep the test servers between scripts; removed once at the end
for s in d1-backends.sh d1b-ftps-tls13.sh d2-data-route.sh d3-repository.sh d4-maintenance.sh; do
  log=out/${s%.sh}.log
  echo "== $s"; timeout 2400 ./$s 2>&1 | mask > "$log" || rc=1; grep -E '^(PASS|FAIL)' "$log"
  case $s in d2-*|d4-*) docker ps -a --format '{{.Names}}' | grep -E "^$PFX-(rclone|caddy|authz|d2|d4)" | xargs -r docker rm -f -v >/dev/null
    docker volume ls -q | grep -E "^$PFX-(sock|authz|dest|d2|d4)" | xargs -r docker volume rm -f >/dev/null ;; esac
done
cleanup
left=$( { docker ps -a --format '{{.Names}}'; docker volume ls -q; docker network ls --format '{{.Name}}'; } | grep "^$PFX-" || true)
[ -z "$left" ] && echo "PASS: no $PFX- resources left" || { echo "FAIL: left over: $left"; rc=1; }
exit $rc
