#!/usr/bin/env bash
# C2: internal proxy verifies client certs, asks the central per request, streams data. Usage: c2-proxy.sh nginx|caddy
source "$(dirname "$0")/lib.sh"; source "$(dirname "$0")/lib-rclone.sh"; source "$(dirname "$0")/lib-proxy.sh"
P=${1:?nginx|caddy}; FAILED=0; net_up; proxy_up $P
URL=https://fw-s0-proxy:8443
c=$(curl_tls -o /dev/null -w %{http_code} $URL/stack-a/config) || true; [ "$c" != 200 ] && [ "$c" != 204 ] && pass "no client cert refused ($c)" || fail "no cert allowed ($c)"
c=$(curl_tls --cert /certs/node-x.pem --key /certs/node-x.key -o /dev/null -w %{http_code} $URL/stack-a/config) || true; [ "$c" != 200 ] && pass "cert from other CA refused ($c)" || fail "rogue cert allowed"
restic_tls node-a stack-a init -q && pass "node-a init stack-a through proxy" || fail "node-a init"
restic_tls node-b stack-b init -q && pass "node-b init stack-b through proxy" || fail "node-b init"
restic_tls node-a stack-b snapshots -q >/dev/null 2>&1 && fail "node-a read stack-b" || pass "node-a refused on stack-b"
c=$(curl_tls --cert /certs/node-a.pem --key /certs/node-a.key -H "X-Client-CN: node-b" -o /dev/null -w %{http_code} $URL/stack-b/config) || true
[ "$c" = 403 ] && pass "spoofed X-Client-CN ignored ($c)" || fail "spoof header worked ($c)"
H=$(curl_tls --cert /certs/node-a.pem --key /certs/node-a.key -H "X-Client-CN: node-b" $URL/channel | grep -i '^x-client-cn' | tr -d '\r')
echo "channel upstream sees: $H"; echo "$H" | grep -q 'node-a' && ! echo "$H" | grep -q 'node-b' && pass "channel gets verified identity, spoof dropped" || fail "channel identity ($H)"
W=$(timeout 15 docker run --rm --network $NET -v $CERTS:/certs:ro curlimages/curl:8.17.0 -s --cacert /certs/test-ca.pem --cert /certs/node-a.pem --key /certs/node-a.key --max-time 3 wss://fw-s0-proxy:8443/channel/ws 2>&1 | head -c 200 || true)
echo "$W" | grep -q 'Request served by' && pass "WebSocket upgrade through proxy with mTLS" || fail "websocket ($W)"
# Throughput: 400 MB random, direct to rclone vs through proxy
V=fw-s0-tp; docker volume rm $V >/dev/null 2>&1 || true; docker volume create $V >/dev/null
docker run --rm -v $V:/v alpine:3.22 sh -c 'for i in 1 2 3 4 5 6 7 8; do head -c 50000000 /dev/urandom > /v/f$i; done'
restic_c rest:http://fw-s0-rclone:8080/direct/ init -q
t0=$(date +%s.%N); RESTIC_DOCKER_ARGS="-v $V:/data:ro" restic_c rest:http://fw-s0-rclone:8080/direct/ backup -q /data; t1=$(date +%s.%N)
t2=$(date +%s.%N); RESTIC_DOCKER_ARGS="-v $V:/data:ro" restic_tls node-a stack-a backup -q /data; t3=$(date +%s.%N)
CALLS=$(docker run --rm -v fw-s0-authstate:/s busybox:1.37 sh -c 'grep -c "^node-a" /s/calls')
echo "direct: $(python3 -c "print(round($t1-$t0,1))")s  via $P: $(python3 -c "print(round($t3-$t2,1))")s  auth calls node-a: $CALLS"
# Revocation takes effect on the next request
docker run --rm -v fw-s0-authstate:/s busybox:1.37 sh -c 'echo node-a > /s/revoked'
restic_tls node-a stack-a snapshots -q >/dev/null 2>&1 && fail "revoked node still reads" || pass "revoked node refused at next request"
docker logs fw-s0-proxy 2>&1 | grep -i -E 'warn|buffer' | head -3 || true
docker volume rm $V >/dev/null; proxy_down; exit $FAILED
