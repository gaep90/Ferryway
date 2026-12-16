#!/usr/bin/env bash
# M2 - external networks, macvlan and ipvlan: read on one node, create identical on the other
# (both directions, Engine 28 <-> 29), parent interface rules, overlaps, fixed addresses, and an
# ARP probe that tells whether an address still answers on the LAN. The LAN is the spike network:
# the nodes' eth0 are the parents. RFC 5737 addresses only.
source "$(dirname "$0")/lib.sh"; FAILED=0
ensure_nodes; mkdir -p "$WORK"
for N in $A $B; do dx $N rm -f app probe >/dev/null 2>&1 || true
  for n in ext-lan ext-ipv t1 t2 t3 t4 m1 m2 m3 m4 m5; do dx $N network rm $n >/dev/null 2>&1 || true; done; done
copy_net() { # copy_net <from> <to> <name>: inspect at API 1.48, POST /networks/create on the other node, diff
  dapi $1 /v1.48/networks/$3 > "$WORK/src.json"
  local body; body=$(python3 -I "$HERE/netbody.py" create < "$WORK/src.json"); note "create body: $body"
  local code; code=$(dpost $2 /v1.48/networks/create "$body"); note "HTTP $code"
  dapi $2 /v1.48/networks/$3 > "$WORK/dst.json"
  if diff <(python3 -I "$HERE/netbody.py" norm < "$WORK/src.json") <(python3 -I "$HERE/netbody.py" norm < "$WORK/dst.json"); then
    pass "$3: $1 -> $2 identical (inspect without Id, Created, Containers)"; else fail "$3: $1 -> $2 differs"; fi
}
echo "== macvlan with range, auxiliary address, mode and labels: A (28) -> B (29)"
dx $A network create -d macvlan --subnet 192.0.2.0/24 --gateway 192.0.2.1 --ip-range 192.0.2.128/25 \
  --aux-address reserved=192.0.2.2 -o parent=eth0 -o macvlan_mode=bridge --label io.example.team=ops ext-lan >/dev/null
dapi $A /v1.48/networks/ext-lan | grep -q '"EnableIPv4":true' && pass "Engine 28 reports EnableIPv4 at API 1.48" || fail "EnableIPv4 missing at 1.48 on 28"
copy_net $A $B ext-lan
echo "== ipvlan l2 on a dotted parent: B (29) -> A (28)"
dx $B network create -d ipvlan --subnet 198.51.100.0/24 --gateway 198.51.100.1 -o parent=eth0.60 -o ipvlan_mode=l2 ext-ipv >/dev/null
copy_net $B $A ext-ipv
docker exec $A test -e /sys/class/net/eth0.60 && pass "A: Docker created the 802.1Q sub-interface eth0.60 for the copy" || fail "eth0.60 not created on A"
for N in $A $B; do dx $N network rm ext-ipv >/dev/null; done
echo "== parent interface rules"
for N in $A $B; do
  e=$(errline "$(dx $N network create -d macvlan --subnet 203.0.113.0/24 -o parent=nosuch0 t1 2>&1)")
  [ -n "$e" ] && pass "$N: missing parent refused: $e" || fail "$N: missing parent accepted"
  e=$(errline "$(dx $N network create -d macvlan --subnet 203.0.113.0/24 -o parent=nosuch0.70 t2 2>&1)")
  [ -n "$e" ] && pass "$N: dotted parent with a missing base refused: $e" || fail "$N: missing base accepted"
  dx $N network create -d macvlan --subnet 203.0.113.0/24 -o parent=eth0.50 t3 >/dev/null
  docker exec $N grep -q 'VID: 50' /proc/net/vlan/eth0.50 && pass "$N: parent eth0.50 created as VLAN 50 of eth0" || fail "$N: eth0.50 not created"
  dx $N network rm t3 >/dev/null
  docker exec $N test -e /sys/class/net/eth0.50 && fail "$N: eth0.50 left behind" || pass "$N: sub-interface Docker created is deleted with the network"
  docker exec $N ip link add link eth0 name eth0.51 type vlan id 51
  dx $N network create -d macvlan --subnet 203.0.113.0/24 -o parent=eth0.51 t4 >/dev/null; dx $N network rm t4 >/dev/null
  docker exec $N test -e /sys/class/net/eth0.51 && pass "$N: a sub-interface that existed before is kept" || fail "$N: pre-existing eth0.51 deleted"
  docker exec $N ip link del eth0.51
  dx $N network create -d macvlan --subnet 203.0.113.0/24 -o parent=eth0 m2 >/dev/null 2>&1 && pass "$N: a second macvlan on the same parent (other subnet) is accepted" || fail "$N: second macvlan on eth0 refused"
  dx $N network create -d ipvlan --subnet 203.0.113.0/25 -o parent=eth0 m3 >/dev/null 2>&1 && fail "$N: overlapping ipvlan accepted" || pass "$N: subnet overlapping another network refused"
  e=$(errline "$(dx $N network create --subnet 192.0.2.0/25 m4 2>&1)")
  [ -n "$e" ] && pass "$N: bridge overlapping the macvlan subnet refused: $e" || fail "$N: overlap accepted"
  dx $N network rm m2 >/dev/null 2>&1 || true
  ifs=$(dx $N run --rm --network none --cap-drop ALL -u 65534 -v /:/host:ro $BB ls /host/sys/class/net | tr '\n' ' ')
  echo "$ifs" | grep -qw eth0 && pass "$N: interfaces listed by an unprivileged probe through /host/sys/class/net: $ifs" || fail "$N: interfaces not readable"
done
echo "== two networks on one parent, with a container on each"
for N in $A $B; do
  for pair in "macvlan macvlan" "macvlan ipvlan"; do set -- $pair
    dx $N rm -f u1 u2 >/dev/null 2>&1 || true; dx $N network rm u1 u2 >/dev/null 2>&1 || true
    dx $N network create -d $1 --subnet 203.0.113.0/26 -o parent=eth0 u1 >/dev/null
    e2=$(errline "$(dx $N network create -d $2 --subnet 203.0.113.64/26 -o parent=eth0 u2 2>&1)")
    dx $N run -d --name u1 --network u1 $BB sleep 1d >/dev/null 2>&1 || true; r1=$(dx $N inspect u1 --format '{{.State.Status}}' 2>/dev/null || true)
    o2=$(dx $N run -d --name u2 --network u2 $BB sleep 1d 2>&1 || true); r2=$(dx $N inspect u2 --format '{{.State.Status}}' 2>/dev/null || true)
    note "$N $1 + $2 on eth0: network 2 ${e2:-created}; container 1 $r1, container 2 ${r2:-none} $(errline "$o2" | sed 's/.*: //' | cut -c1-80)"
    if [ "$r1" = running ] && [ "$r2" = running ]; then pass "$N: $1 and $2 on the same parent both carry a running container"
    else note "$N: $1 + $2 on one parent: the second cannot be used"; MIXED="${MIXED:-} $N:$1+$2"; fi
    dx $N rm -f u1 u2 >/dev/null 2>&1 || true; dx $N network rm u1 u2 >/dev/null 2>&1 || true
  done
done
[ -n "${MIXED:-}" ] && note "pairs that cannot share a parent:$MIXED"
echo "== fixed address on macvlan, ARP probe from the other node"
dx $A run -d --name app --network ext-lan --ip 192.0.2.50 $BB httpd -f -p 80 >/dev/null; sleep 1
arp() { dx $B run --rm --name probe --network ext-lan --cap-drop ALL --cap-add NET_RAW --security-opt no-new-privileges $BB \
  arping -D -c 2 -w 3 -I eth0 192.0.2.50 >/dev/null 2>&1; }   # -D: duplicate address detection, sender 0.0.0.0, exit 1 on a reply
arp && fail "running address not seen" || pass "B: arping -D sees 192.0.2.50 answering on A (exit 1)"
dx $B run -d --name app --network ext-lan --ip 192.0.2.50 $BB httpd -f -p 80 >/dev/null 2>&1 \
  && note "B: the Engine started a second container on 192.0.2.50 while A's runs (it cannot see other nodes)" && pass "duplicate fixed address is not prevented by Docker" || fail "B refused the duplicate"
dx $B rm -f app >/dev/null
dx $A stop -t 1 app >/dev/null
arp && pass "B: no answer once A's container is stopped (exit 0)" || fail "stopped address still answers"
dx $B run -d --name app --network ext-lan --ip 192.0.2.50 $BB httpd -f -p 80 >/dev/null && pass "B: same fixed address starts after the stop"
for N in $A $B; do dx $N rm -f app >/dev/null; dx $N network rm ext-lan >/dev/null; done
exit $FAILED
