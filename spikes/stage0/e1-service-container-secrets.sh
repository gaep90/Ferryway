#!/usr/bin/env bash
# E1: repository password and client cert reach the service container through stdin only.
# They must not appear in docker inspect, docker logs, docker diff or on disk (tmpfs only).
source "$(dirname "$0")/lib.sh"; source "$(dirname "$0")/lib-rclone.sh"; source "$(dirname "$0")/lib-proxy.sh"
FAILED=0; net_up; proxy_up nginx
PW="e1-$(head -c 12 /dev/urandom | od -An -tx1 | tr -d ' \n')"   # random per run, test only
KEYMARK=$(sed -n 2p $CERTS/node-a.key)                             # a line of the private key
V=fw-s0-e1; docker volume rm $V >/dev/null 2>&1 || true; docker volume create $V >/dev/null
docker run --rm -v $V:/v alpine:3.22 sh -c 'head -c 200000000 /dev/urandom > /v/f'
# Stand-in for the agent's helper mode: line 1 = password, rest = PEM bundle.
HELPER='IFS= read -r RESTIC_PASSWORD; export RESTIC_PASSWORD; umask 077; cat > /run/fw/client.pem
exec restic --cacert /certs/test-ca.pem --tls-client-cert /run/fw/client.pem "$@"'
run() { { printf '%s\n' "$PW"; cat $CERTS/node-a.bundle.pem; } | docker run -i --name fw-s0-svc --network $NET \
  --tmpfs /run/fw:mode=0700,size=1m --tmpfs /root/.cache --tmpfs /tmp --read-only -v $CERTS/test-ca.pem:/certs/test-ca.pem:ro -v $V:/data:ro \
  -e RESTIC_REPOSITORY=rest:https://fw-s0-proxy:8443/stack-a/ --entrypoint sh $RESTIC_IMG -c "$HELPER" sh "$@"; }
docker rm -f fw-s0-svc >/dev/null 2>&1 || true
run init -q && docker rm fw-s0-svc >/dev/null && pass "init with secrets from stdin"
run backup --limit-upload 20480 -q /data > /tmp/claude-e1-bk.log 2>&1 &
sleep 5
docker inspect fw-s0-svc > /tmp/claude-e1-inspect.json
grep -q "$PW" /tmp/claude-e1-inspect.json && fail "password in docker inspect" || pass "password not in docker inspect"
grep -qF -- "$KEYMARK" /tmp/claude-e1-inspect.json && fail "key in docker inspect" || pass "key not in docker inspect"
docker diff fw-s0-svc | grep -q client.pem && fail "cert file in container layer" || pass "cert file not in container layer (docker diff)"
docker exec fw-s0-svc sh -c 'grep " /run/fw " /proc/mounts' | grep -q tmpfs && pass "/run/fw is tmpfs (memory)" || fail "/run/fw not tmpfs"
wait
docker logs fw-s0-svc 2>&1 | grep -q -e "$PW" -e "$KEYMARK" && fail "secret in docker logs" || pass "no secret in docker logs"
docker rm fw-s0-svc >/dev/null
docker rm -f fw-s0-svc >/dev/null 2>&1 || true
run snapshots 2>/dev/null | grep -q /data && pass "backup landed through proxy" || fail "no snapshot"; docker rm -f fw-s0-svc >/dev/null 2>&1 || true
rm -f /tmp/claude-e1-inspect.json; docker volume rm $V >/dev/null; proxy_down; exit $FAILED
