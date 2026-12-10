#!/usr/bin/env bash
# C7: a macvlan network recreated from its inspected settings works with the stack's fixed IPs.
# Single host only: parent is a throwaway dummy interface, addresses from 192.0.2.0/24 (RFC 5737).
source "$(dirname "$0")/lib.sh"; FAILED=0
D=$(cd "$(dirname "$0")" && pwd)/compose/c7; P=fwc7; IF=fws0dummy
HOSTNET="docker run --rm --privileged --net=host alpine:3.22"
cleanup() { docker compose -p $P -f $D/compose.yaml down >/dev/null 2>&1 || true; docker network rm fw-s0-mv >/dev/null 2>&1 || true; $HOSTNET ip link del $IF 2>/dev/null || true; }
cleanup; $HOSTNET sh -c "ip link add $IF type dummy && ip link set $IF up"
docker network create -d macvlan --subnet 192.0.2.0/24 --gateway 192.0.2.1 --ip-range 192.0.2.0/26 \
  -o parent=$IF -o macvlan_mode=bridge --label io.example.owner=test fw-s0-mv >/dev/null
docker compose -p $P -f $D/compose.yaml up -d >/dev/null 2>&1
docker exec $P-probe-1 ping -c1 -W2 192.0.2.10 >/dev/null && pass "original network: fixed IP reachable" || fail "original ping"
# "Old node": read settings
SPEC=$(docker network inspect fw-s0-mv | python3 -c 'import sys,json; n=json.load(sys.stdin)[0]; print(json.dumps({k:n[k] for k in ("Driver","Options","IPAM","Labels","Internal","EnableIPv6","Attachable")}, sort_keys=True))')
docker compose -p $P -f $D/compose.yaml down >/dev/null 2>&1; docker network rm fw-s0-mv >/dev/null
# "New node": recreate from settings only
ARGS=$(echo "$SPEC" | python3 -c '
import sys,json; n=json.load(sys.stdin); a=["-d",n["Driver"]]
for c in n["IPAM"]["Config"]:
    a+=["--subnet",c["Subnet"]]; a+=["--gateway",c["Gateway"]] if c.get("Gateway") else []; a+=["--ip-range",c["IPRange"]] if c.get("IPRange") else []
for k,v in n["Options"].items(): a+=["-o",f"{k}={v}"]
for k,v in (n["Labels"] or {}).items(): a+=["--label",f"{k}={v}"]
print(" ".join(a))')
echo "recreate args: $ARGS"
docker network create $ARGS fw-s0-mv >/dev/null
SPEC2=$(docker network inspect fw-s0-mv | python3 -c 'import sys,json; n=json.load(sys.stdin)[0]; print(json.dumps({k:n[k] for k in ("Driver","Options","IPAM","Labels","Internal","EnableIPv6","Attachable")}, sort_keys=True))')
[ "$SPEC" = "$SPEC2" ] && pass "recreated network has identical settings" || { fail "settings differ"; diff <(echo "$SPEC"|python3 -m json.tool) <(echo "$SPEC2"|python3 -m json.tool); }
docker compose -p $P -f $D/compose.yaml up -d >/dev/null 2>&1
IP=$(docker inspect $P-app-1 --format '{{(index .NetworkSettings.Networks "fw-s0-mv").IPAddress}}')
[ "$IP" = 192.0.2.10 ] && pass "fixed IP kept ($IP)" || fail "IP $IP"
docker exec $P-probe-1 ping -c1 -W2 192.0.2.10 >/dev/null && pass "recreated network: fixed IP reachable" || fail "ping after recreate"
cleanup; exit $FAILED
