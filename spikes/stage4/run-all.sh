#!/usr/bin/env bash
# Run every stage 4 check; logs (host paths masked) go to out/. Needs Docker and the pinned
# images (docker:29.1-cli, busybox:1.37, portainer/portainer-ce:2.45.5 and 2.39.9; K8+ also
# docker:28.0.4-dind, docker:29.10.0-dind, docker:29.10.0-cli, portainer/agent:2.45.5 and 2.39.9,
# gitea/gitea:1.27.3, docker/compose-bin:v5.8.0, alpine/openssl:3.5.4, python:3.13-slim,
# golang:1.27-alpine) and internet access (registry, Portainer source, release downloads).
# K8 and K9 start privileged Docker-in-Docker daemons.
# Optional: HASH_IMG2=docker:<other>-cli adds a second Compose version to K2. K9 also takes a node
# image and an agent version: k9-portainer-agent.sh 2.45.5 docker:28.0.4-dind 2.39.9 (mixed versions).
set -uo pipefail
cd "$(dirname "$0")"; mkdir -p out
rc=0
for s in k1-compose-labels.sh k2-definition-drift.sh "k3-portainer.sh 2.45.5" "k3-portainer.sh 2.39.9" \
         k4-volumes-binds.sh k5-local-images.sh k6-health-order.sh k7-api-versions.sh \
         k8-engine28.sh "k9-portainer-agent.sh 2.45.5" "k9-portainer-agent.sh 2.39.9" \
         "k10-portainer-git.sh 2.45.5" "k10-portainer-git.sh 2.39.9" "k11-portainer-https.sh 2.45.5" \
         "k11-portainer-https.sh 2.39.9" k12-helper-caps.sh k13-compose-standalone.sh; do
  log=out/$(echo "$s" | sed 's/\.sh//' | tr ' ' '-').log
  echo "== $s"; timeout 900 ./$s 2>&1 | sed -e "s#$PWD/.work#<work>#g" -e "s#$PWD#<spike>#g" > "$log"
  [ "${PIPESTATUS[0]}" = 0 ] || rc=1; grep -E '^(PASS|FAIL)' "$log"
done
left=$( { docker ps -a --format '{{.Names}}'; docker volume ls -q; docker network ls --format '{{.Name}}'; \
          docker images --format '{{.Repository}}'; } | grep -E '^(fwprep|fw-s4)-' || true)
[ -z "$left" ] && echo "PASS: no fwprep- or fw-s4- resources left" || { echo "FAIL: left over: $left"; rc=1; }
exit $rc
