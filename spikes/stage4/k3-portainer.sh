#!/usr/bin/env bash
# K3: Portainer stack containers and matching. Usage: k3-portainer.sh <portainer version>
source "$(dirname "$0")/lib.sh"; FAILED=0; trap cleanup EXIT; cleanup
V=${1:?version}; PORT=${K3_PORT:-19410}; mkdir -p "$HERE/out"
E=$WORK/fwprep-k3-ext; fresh fwprep-k3-ext k2
dc $E up -d app 2>&1 | tail -1                       # a project Portainer did not create
docker run -d --name fwprep-portainer -p 127.0.0.1:$PORT:9000 -v /var/run/docker.sock:/var/run/docker.sock \
  -v fwprep-portainer-data:/data portainer/portainer-ce:$V >/dev/null
TOK=""; for i in $(seq 30); do sleep 1   # setup token from the logs, never printed
TOK=$(docker logs fwprep-portainer 2>&1 | sed "s/\x1b\[[0-9;]*m//g" | grep -o "setup_token=\[\?[A-Za-z0-9_-]*" | head -1 | sed "s/.*=\[\?//" || true); [ -n "$TOK" ] && break; done
SETUP_TOKEN=$TOK python3 "$HERE/k3_portainer.py" http://127.0.0.1:$PORT "$HERE/out/k3-$V" || FAILED=1
dc $WORK -p fwprep-k3-ext down -v >/dev/null 2>&1 || true
exit $FAILED
