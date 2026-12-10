#!/usr/bin/env bash
# Run c5_e3_portainer.py against a throwaway Portainer CE. Usage: c5-e3-portainer.sh <version>
set -euo pipefail; V=${1:?version}
docker rm -f fw-s0-portainer >/dev/null 2>&1 || true; docker volume rm fw-s0-portainer-data >/dev/null 2>&1 || true
docker run -d --name fw-s0-portainer -p 127.0.0.1:19000:9000 -v /var/run/docker.sock:/var/run/docker.sock \
  -v fw-s0-portainer-data:/data portainer/portainer-ce:$V >/dev/null
sleep 4
TOK=$(docker logs fw-s0-portainer 2>&1 | sed "s/\x1b\[[0-9;]*m//g" | grep -o "setup_token=\[\?[A-Za-z0-9_-]*" | head -1 | sed "s/.*=\[\?//" || true)
rc=0; SETUP_TOKEN=$TOK python3 "$(dirname "$0")/c5_e3_portainer.py" http://127.0.0.1:19000 || rc=$?
docker rm -f fw-s0-portainer >/dev/null; docker volume rm fw-s0-portainer-data >/dev/null; exit $rc
