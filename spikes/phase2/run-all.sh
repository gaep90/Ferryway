#!/usr/bin/env bash
# Run every phase 2 (migration, agent side) check; logs (host paths masked) go to out/.
# Needs Docker on this host, privileged containers (Docker-in-Docker "nodes") and the images
# docker:28.0.4-dind, docker:29.10.0-dind, busybox:1.37, restic/restic:0.20.0,
# rclone/rclone:1.76.1, registry:3.0.0, python:3.13-slim; M4 pulls busybox:1.37 checks from
# Docker Hub (registry API only). Every object is named "${PFX:-p2-design-agent}-*" and removed
# at the end; the nodes' listeners, interfaces and restarts stay inside the dind containers.
set -uo pipefail
cd "$(dirname "$0")"; mkdir -p out
source ./lib.sh; set +e
cleanup
rc=0
for s in m1-ports.sh m2-networks.sh m3-restart-policy.sh m4-images.sh m5-space-names.sh m6-hot-cold-copy.sh; do
  log=out/${s%.sh}.log
  echo "== $s"; timeout 1200 ./$s 2>&1 | mask > "$log"
  st=${PIPESTATUS[0]}; grep -E '^(PASS|FAIL)' "$log"
  [ "$st" = 0 ] || { echo "FAIL: $s exited $st"; rc=1; }
done
cleanup
left=$( { docker ps -a --format '{{.Names}}'; docker volume ls -q; docker network ls --format '{{.Name}}'; } | grep "^$PFX-" || true)
[ -z "$left" ] && echo "PASS: no $PFX- resources left" || { echo "FAIL: left over: $left"; rc=1; }
exit $rc
