#!/usr/bin/env bash
# K10: Portainer git stacks (Q3): does Portainer return repository credentials?
# Usage: k10-portainer-git.sh <portainer version>. A pinned Gitea (gitea/gitea:1.27.3) on the private
# fw-s4-net serves a private repository; Portainer CE deploys it on a local-socket environment.
PFX=fw-s4; source "$(dirname "$0")/lib.sh"; FAILED=0; trap cleanup EXIT; cleanup
V=${1:?version}; G=$PFX-k10-gitea; P=$PFX-k10-portainer
GIT_PW=test-only-git-pw-4821   # invented; must equal k10_portainer_git.py
net
docker run -d --name $G --network $PFX-net -e GITEA__security__INSTALL_LOCK=true \
  -e GITEA__server__ROOT_URL=http://$G:3000/ -e GITEA__database__DB_TYPE=sqlite3 \
  -e GITEA__service__DISABLE_REGISTRATION=true gitea/gitea:1.27.3 >/dev/null
for i in $(seq 60); do docker exec -u git $G gitea admin user list >/dev/null 2>&1 && break; sleep 1; done
docker exec -u git $G gitea admin user create --username fwtest --password "$GIT_PW" --email fwtest@example.test \
  --must-change-password=false >/dev/null && pass "gitea user created" || fail "gitea user"
docker run -d --name $P --network $PFX-net -v /var/run/docker.sock:/var/run/docker.sock \
  -v $P-data:/data portainer/portainer-ce:$V >/dev/null
SETUP_TOKEN=$(setup_token $P) pyrun "$HERE/k10_portainer_git.py" http://$P:9000 http://$G:3000 "$HERE/out/k10-$V" || FAILED=1
echo "== at rest in Portainer's data volume (file names only)"
docker run --rm --name $PFX-k10-ls -v $P-data:/data:ro $BB sh -c "grep -rl -- '$GIT_PW' /data 2>/dev/null | sed 's#^#  contains the password: #'; true"
exit $FAILED
