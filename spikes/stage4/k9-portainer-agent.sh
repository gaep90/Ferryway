#!/usr/bin/env bash
# K9: Portainer agent-type environment (Q1, Q2, Q6).
# Usage: k9-portainer-agent.sh <portainer version> [node dind image, default docker:28.0.4-dind] [agent version, default = portainer]
# The "remote node" is a Docker Engine 28.0.4 daemon in privileged Docker-in-Docker running the
# pinned portainer/agent of the same version (Portainer's documented agent command), reachable only on
# the private fw-s4-net. Portainer CE (same version) runs on this host with a local-socket
# environment too. Python runs in the central's runtime image. Invented values only.
PFX=fw-s4; source "$(dirname "$0")/lib.sh"; FAILED=0; trap cleanup EXIT; cleanup
V=${1:?version}; NODE_IMG=${2:-docker:28.0.4-dind}; AV=${3:-$V}; N=$PFX-k9-node; P=$PFX-k9-portainer
dind "$N" "$NODE_IMG" || exit 1; echo "node engine: $NODE_IMG, portainer/agent:$AV"
to_dind "$N" portainer/agent:$AV busybox:1.37
docker exec $N docker run -d --name fw-s4-k9-pagent -p 9001:9001 --restart always \
  -v /var/run/docker.sock:/var/run/docker.sock -v /var/lib/docker/volumes:/var/lib/docker/volumes \
  portainer/agent:$AV >/dev/null
docker exec $N docker network create --subnet 198.51.100.0/24 fw-s4-k9-net >/dev/null
docker exec $N docker run -d --name fw-s4-k9-single -v fw-s4-k9-vol:/data --network fw-s4-k9-net busybox:1.37 sleep 3600 >/dev/null
docker run -d --name $P --network $PFX-net -v /var/run/docker.sock:/var/run/docker.sock \
  -v $P-data:/data portainer/portainer-ce:$V >/dev/null
TOK=$(setup_token $P)
DIG=$(hub_digest busybox 1.36.1); [ -n "$DIG" ] || { fail "digest lookup"; exit 1; }
echo "== source: EndpointType and EndpointCreationType enums (portainer/portainer at $V)"
curl -s "https://raw.githubusercontent.com/portainer/portainer/$V/api/portainer.go" \
  | awk '/_ EndpointType = iota/{f=1;n=0;next} f&&/^\t[A-Z][A-Za-z]*$/{n++; print "  EndpointType " n " = " $1} f&&/^\)/{f=0}'
curl -s "https://raw.githubusercontent.com/portainer/portainer/$V/api/http/handler/endpoints/endpoint_create.go" \
  | awk '/_ endpointCreationEnum = iota/{f=1;n=0;next} f&&/^\t[a-z][A-Za-z]*$/{n++; print "  EndpointCreationType " n " = " $1} f&&/^\)/{f=0}'
rm -f "$HERE/out/k9-$V-go" "$HERE/out/k9-$V-agent-stack-workdir.txt"
SETUP_TOKEN=$TOK HOST_ENGINE_ID=$(docker info --format '{{.ID}}') DIGEST_REF="busybox@$DIG" \
  pyrun "$HERE/k9_portainer_agent.py" http://$P:9000 tcp://$N:9001 http://$N:2375 "$HERE/out/k9-$V" &
py=$!
for i in $(seq 300); do [ -s "$HERE/out/k9-$V-agent-stack-workdir.txt" ] && break; kill -0 $py 2>/dev/null || break; sleep 1; done
wd=$(cat "$HERE/out/k9-$V-agent-stack-workdir.txt" 2>/dev/null || true)
if [ -n "$wd" ]; then   # while the stack is deployed
  docker exec $N test -e "$wd" && note "agent stack working_dir exists on the node: yes" || note "agent stack working_dir exists on the node: no"
  docker run --rm --name $PFX-k9-ls -v $P-data:/data:ro $BB sh -c "test -e '$wd/docker-compose.yml'" \
    && note "its compose file exists in Portainer's data volume: yes" || note "its compose file exists in Portainer's data volume: no"
fi
touch "$HERE/out/k9-$V-go"; wait $py || FAILED=1
rm -f "$HERE/out/k9-$V-go" "$HERE/out/k9-$V-agent-stack-workdir.txt"
docker exec $N docker ps -a --filter label=com.docker.compose.project=fw-s4-k9 --format '{{.Names}}' | grep -q . \
  && fail "stack containers left on the node" || pass "agent: stack deleted through Portainer, containers gone from the node"
docker rmi "busybox@$DIG" >/dev/null 2>&1 || true
exit $FAILED
