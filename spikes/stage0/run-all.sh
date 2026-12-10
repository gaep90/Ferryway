#!/usr/bin/env bash
# Run every stage 0 check. Needs Docker; pulls pinned images. Some checks take minutes.
set -uo pipefail
cd "$(dirname "$0")"; ./gen-certs.sh >/dev/null
rc=0
for s in c1-e2-rclone-append-only.sh c3-restore-delete.sh c4b-resume-after-index-flush.sh \
         "c2-proxy.sh nginx" "c2-proxy.sh caddy" e1-service-container-secrets.sh e4-readonly-restore.sh \
         c6-compose-precreated-volume.sh c8-compose-from-agent.sh "c5-e3-portainer.sh 2.45.5" \
         "c5-e3-portainer.sh 2.39.9" c7-macvlan-recreate.sh; do
  echo "== $s"; timeout 900 ./$s || rc=1
done
rm -rf .certs; docker network rm fw-s0 >/dev/null 2>&1 || true
exit $rc
