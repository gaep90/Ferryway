#!/usr/bin/env bash
# Run every stage 4 check; logs (host paths masked) go to out/. Needs Docker and the pinned
# images (docker:29.1-cli, busybox:1.37, portainer/portainer-ce:2.45.5 and 2.39.9).
# Optional: HASH_IMG2=docker:<other>-cli adds a second Compose version to K2.
set -uo pipefail
cd "$(dirname "$0")"; mkdir -p out
rc=0
for s in k1-compose-labels.sh k2-definition-drift.sh "k3-portainer.sh 2.45.5" "k3-portainer.sh 2.39.9" \
         k4-volumes-binds.sh k5-local-images.sh k6-health-order.sh k7-api-versions.sh; do
  log=out/$(echo "$s" | tr ' ' '-' | sed 's/\.sh//').log
  echo "== $s"; timeout 900 ./$s > "$log" 2>&1 || rc=1; grep -E '^(PASS|FAIL)' "$log"
done
left=$( { docker ps -a --format '{{.Names}}'; docker volume ls -q; docker network ls --format '{{.Name}}'; \
          docker images --format '{{.Repository}}'; } | grep '^fwprep-' || true)
[ -z "$left" ] && echo "PASS: no fwprep- resources left" || { echo "FAIL: left over: $left"; rc=1; }
exit $rc
