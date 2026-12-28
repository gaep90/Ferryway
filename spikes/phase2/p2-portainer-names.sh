#!/usr/bin/env bash
# Phase 2 spike: Portainer stack names across environments and DELETE versus named volumes.
# Usage: p2-portainer-names.sh <portainer version>. Objects are named ${P2_PREFIX:-fw-p2spike}-*.
set -euo pipefail
V=${1:?portainer version}
P=${P2_PREFIX:-fw-p2spike}
NET=$P-net
cleanup() {
  docker rm -f "$P-portainer" "$P-engine-a" "$P-engine-b" >/dev/null 2>&1 || true
  docker volume rm "$P-portainer-data" >/dev/null 2>&1 || true
  docker network rm "$NET" >/dev/null 2>&1 || true
}
trap cleanup EXIT
cleanup
docker network create "$NET" >/dev/null
for e in a b; do
  docker run -d --privileged --name "$P-engine-$e" --network "$NET" -e DOCKER_TLS_CERTDIR= \
    docker:28.0.4-dind --host tcp://0.0.0.0:2375 >/dev/null
done
for e in a b; do
  for _ in $(seq 60); do docker exec "$P-engine-$e" docker info >/dev/null 2>&1 && break; sleep 1; done
  docker save alpine:3.22 | docker exec -i "$P-engine-$e" docker load >/dev/null
done
docker run -d --name "$P-portainer" --network "$NET" -p 127.0.0.1::9000 \
  -v "$P-portainer-data:/data" "portainer/portainer-ce:$V" >/dev/null
PORT=$(docker port "$P-portainer" 9000/tcp | head -1 | sed 's/.*://')
sleep 4
TOK=$(docker logs "$P-portainer" 2>&1 | sed "s/\x1b\[[0-9;]*m//g" | grep -o "setup_token=\[\?[A-Za-z0-9_-]*" | head -1 | sed "s/.*=\[\?//" || true)
SETUP_TOKEN=$TOK python3 "$(dirname "$0")/p2_portainer_names.py" "http://127.0.0.1:$PORT" \
  "tcp://$P-engine-a:2375" "tcp://$P-engine-b:2375"
