#!/usr/bin/env bash
# K8: Docker Engine 28.0 (API 1.48) as the minimum. Real daemons in privileged Docker-in-Docker
# (docker:28.0.4-dind and docker:29.10.0-dind, pinned), same fixtures in both: a Compose project
# (bundled Compose, then standalone Compose 5.8.0), a standalone `docker run` container with a
# named volume, a bind and a healthcheck, a user network. Then the inventory calls, raw at
# /v1.48 (and /v1.57 on 29), and through the agent's own client module (moby/client v0.6.4).
PFX=fw-s4; source "$(dirname "$0")/lib.sh"; FAILED=0; trap cleanup EXIT; cleanup
compose_bin
for e in 28:docker:28.0.4-dind 29:docker:29.10.0-dind; do
  n=$PFX-k8-e${e%%:*}; img=${e#*:}
  dind "$n" "$img" || { fail "dind $img did not start"; exit 1; }
  to_dind "$n" "$BB"   # no registry pull (Docker Hub limits anonymous pulls)
  echo "== $img: bundled Compose $(docker exec $n docker compose version --short)"
  docker exec $n sh -c 'mkdir -p /srv/fw-s4-k8-bind'
  docker cp "$HERE/compose/k2" "$n:/srv/fw-s4-k8" >/dev/null
  docker cp "$WORK/bin/docker-compose" "$n:/usr/local/bin/compose-5.8.0" >/dev/null
  docker exec $n docker network create --subnet 192.0.2.0/24 --label fw.test=k8 fw-s4-k8-net >/dev/null
  docker exec -w /srv/fw-s4-k8 $n docker compose -p fw-s4-k8 up -d --quiet-pull 2>&1 | tail -1
  docker exec -w /srv/fw-s4-k8 $n compose-5.8.0 -p fw-s4-k8b up -d 2>&1 | tail -1
  [ "$(docker exec $n docker inspect fw-s4-k8b-app-1 --format '{{.State.Status}}')" = running ] \
    && pass "$img: standalone Compose 5.8.0 deploys a project" || fail "$img: Compose 5.8.0 up"
  h1=$(docker exec $n docker inspect fw-s4-k8b-app-1 --format '{{index .Config.Labels "com.docker.compose.config-hash"}}')
  h2=$(docker exec -w / $n compose-5.8.0 -p fw-s4-k8b --project-directory /srv/fw-s4-k8 -f /srv/fw-s4-k8/compose.yaml config --hash app | awk '{print $2}')
  [ -n "$h1" ] && [ "$h1" = "$h2" ] && pass "$img: Compose 5.8.0 config --hash equals the up label" || fail "$img: hash"
  for svc in app web; do   # informational: hash of the bundled Compose's deployment, recomputed by 5.8.0
    a=$(docker exec $n docker inspect fw-s4-k8-$svc-1 --format '{{index .Config.Labels "com.docker.compose.config-hash"}}')
    b=$(docker exec -w / $n compose-5.8.0 -p fw-s4-k8 --project-directory /srv/fw-s4-k8 -f /srv/fw-s4-k8/compose.yaml config --hash $svc | awk '{print $2}')
    note "$img: service $svc deployed by bundled Compose, 5.8.0 hash equal: $( [ "$a" = "$b" ] && echo yes || echo no)"
  done
  docker exec $n docker run -d --name fw-s4-k8-single --restart unless-stopped --health-cmd true --health-interval 2s \
    -v fw-s4-k8-vol:/data -v /srv/fw-s4-k8-bind:/bind:ro --network fw-s4-k8-net -p 127.0.0.1:18080:8080 \
    -e FW_EXAMPLE=example busybox:1.37 sleep 3600 >/dev/null
done
sleep 5   # let the healthcheck report
echo "== raw inventory calls"
pyrun "$HERE/k8_inventory.py" e28@1.48=http://$PFX-k8-e28:2375@1.48 e29@1.48=http://$PFX-k8-e29:2375@1.48 \
  e29@1.57=http://$PFX-k8-e29:2375@1.57 || FAILED=1
echo "== agent client module (moby/client v0.6.4), API negotiated"
docker run --rm --name $PFX-k8-go -u "$(id -u):$(id -g)" -e HOME=/tmp -e GOCACHE=/src/.cache/go-build \
  -e GOMODCACHE=/src/.cache/go-mod -e GOFLAGS=-modcacherw -e CGO_ENABLED=0 --network $PFX-net \
  -v "$HERE/../..:/src" -w /src/spikes/stage4/k8client golang:1.27-alpine \
  go run . e28=tcp://$PFX-k8-e28:2375 e29=tcp://$PFX-k8-e29:2375 || FAILED=1
echo "== Docker CLI 29.10 (client) against Engine 28"
docker run --rm --name $PFX-k8-cli --network $PFX-net -e DOCKER_HOST=tcp://$PFX-k8-e28:2375 docker:29.10.0-cli \
  docker version --format '  client {{.Client.Version}} API {{.Client.APIVersion}} -> server {{.Server.Version}} API {{.Server.APIVersion}}' \
  && pass "Docker CLI 29.10 negotiates down to Engine 28.0" || fail "CLI 29.10 vs Engine 28"
exit $FAILED
