#!/usr/bin/env bash
# M1 - published ports: what the source declares, what counts as occupied on the arrival node,
# and whether an unprivileged probe sees the node's listeners without the host network.
# Nodes A (28.0.4), B (29.10.0) and C (29.10.0 with --userland-proxy=false). Listeners are
# made inside the nodes (busybox nc/httpd), never on this host.
source "$(dirname "$0")/lib.sh"; FAILED=0; UDPMISS=""
ensure_nodes
C=$PFX-c
docker inspect $C >/dev/null 2>&1 || { NODE_ENV=DOCKER_IGNORE_BR_NETFILTER_ERROR=1 node $C $DIND29 --userland-proxy=false; to_node $C $BB; }
for N in $B $C $A; do
  dx $N rm -f p-web p-lo p-created p-stopped p-hostnet >/dev/null 2>&1 || true; docker exec $N pkill nc || true
  echo "== $N ($(dx $N version --format '{{.Server.Version}}'), userland-proxy $([ $N = $C ] && echo off || echo on))"
  dx $N run -d --name p-web -p 18080:80 -p 18053:53/udp $BB sh -c 'httpd -f -p 80 & nc -lu -p 53 & wait' >/dev/null
  dx $N run -d --name p-lo -p 127.0.0.1:18081:80 $BB httpd -f -p 80 >/dev/null
  dx $N create --name p-created -p 18082:80 $BB httpd -f -p 80 >/dev/null
  dx $N run -d --name p-stopped -p 18084:80 $BB httpd -f -p 80 >/dev/null; dx $N stop -t 1 p-stopped >/dev/null
  docker exec -d $N nc -l -p 18090                 # a host process (outside Docker), TCP
  docker exec -d $N nc -lu -p 18091                # a host process, UDP
  dx $N run -d --name p-hostnet --network host $BB httpd -f -p 18092 >/dev/null
  sleep 2
  note "declared vs runtime ports (HostConfig.PortBindings | NetworkSettings.Ports):"
  for c in p-web p-lo p-created p-stopped; do note "  $c $(dx $N inspect $c --format '{{.State.Status}} {{json .HostConfig.PortBindings}} | {{json .NetworkSettings.Ports}}')"; done
  [ "$(dx $N inspect p-stopped --format '{{json .NetworkSettings.Ports}}')" = "{}" ] && [ "$(dx $N inspect p-stopped --format '{{len .HostConfig.PortBindings}}')" = 1 ] \
    && pass "$N: a stopped container keeps its bindings only in HostConfig.PortBindings" || fail "$N: stopped container bindings"
  L=$(listeners $N | grep -E ':(1808[0-9]|1809[0-9]|18053)$' | tr '\n' ' ')
  note "listeners read through /host/proc/1/net by a --network none, --cap-drop ALL probe: $L"
  for want in "tcp 0.0.0.0:18080" "tcp 127.0.0.1:18081" "udp 0.0.0.0:18053" "tcp :::18090" "udp :::18091" "tcp :::18092"; do
    echo "$L" | grep -q "$want" && pass "$N: probe sees $want" || fail "$N: probe misses $want"; done
  echo "$L" | grep -q ":18082\|:18084" && fail "$N: created/stopped container holds a port" || pass "$N: created and stopped containers hold no listener"
  self=$(dx $N run --rm --network none -v /:/host:ro $BB sh -c 'grep -c . /host/proc/net/tcp')
  [ "$self" = 1 ] && pass "$N: /host/proc/net is the probe's own (empty) namespace, /host/proc/1/net is the node's" || fail "$N: /host/proc/net shows $self lines"
  uid=$(dx $N run --rm --network none --cap-drop ALL -u 65534 -v /:/host:ro $BB sh -c 'head -1 /host/proc/1/net/tcp >/dev/null && echo ok')
  [ "$uid" = ok ] && pass "$N: readable as uid 65534 without capabilities" || fail "$N: /host/proc/1/net not readable unprivileged"
  docker exec $N ip link add p2dummy0 type dummy 2>/dev/null || true; docker exec $N ip addr add 192.0.2.10/24 dev p2dummy0 2>/dev/null || true; docker exec $N ip link set p2dummy0 up
  addrs=$(dx $N run --rm --network none --cap-drop ALL -u 65534 -v /:/host:ro $BB sh -c 'awk "/32 host LOCAL/{print prev} {prev=\$2}" /host/proc/1/net/fib_trie | sort -u | tr "\n" " "; echo; awk "{print \$1, \$6}" /host/proc/1/net/if_inet6 | tr "\n" ";"')
  note "node addresses: IPv4 (fib_trie LOCAL) $(echo "$addrs" | head -1); IPv6 (if_inet6) $(echo "$addrs" | tail -1 | cut -c1-120)"
  echo "$addrs" | head -1 | grep -qw 192.0.2.10 && pass "$N: local IPv4 addresses (a dummy 192.0.2.10 included) read from /host/proc/1/net/fib_trie" || fail "$N: fib_trie"
  docker exec $N ip link del p2dummy0
  note "start of a second container on a held port (Engine refusals):"
  try() { local name=$1; shift; out=$(dx $N run -d --name $name "$@" $BB httpd -f -p 80 2>&1); rc=$?
    note "  $name ($*): $([ $rc = 0 ] && echo STARTED || echo "refused: $(errline "$out" | sed 's/.*: //' | cut -c1-90)")"; dx $N rm -f $name >/dev/null 2>&1; return $rc; }
  try t-dup -p 18080:80 && fail "$N: duplicate published port started" || pass "$N: published port held by a container: refused"
  try t-created -p 18082:80 && pass "$N: port of a created (never started) container: accepted, so that container would fail later" || fail "$N: created container port"
  try t-hostproc -p 18090:80 && fail "$N: host TCP listener not detected by the Engine" || pass "$N: host TCP listener: refused"
  try t-lo-vs-any -p 127.0.0.1:18080:80 && fail "$N: specific IP vs wildcard started" || pass "$N: 127.0.0.1 vs a 0.0.0.0 binding: refused"
  try t-any-vs-lo -p 18081:80 && fail "$N: wildcard vs specific started" || pass "$N: 0.0.0.0 vs a 127.0.0.1 binding: refused"
  if try t-udp-held -p 18091:80/udp; then note "  => $N does NOT detect a host UDP listener: the container shadows it silently"; UDPMISS="$UDPMISS $N"; else pass "$N: host UDP listener: refused"; fi
  try t-tcp-vs-udp -p 18091:80 && pass "$N: same number, other protocol: accepted" || fail "$N: tcp vs udp"
  try t-ip-absent -p 192.0.2.10:18093:80 && fail "$N: address not on the node accepted" || pass "$N: host address not on the node: refused at start"
  try t-hostnet -p 18092:80 && fail "$N: host-network listener not detected" || pass "$N: listener of a host-network container: refused"
  dx $N rm -f p-web p-lo p-created p-stopped p-hostnet >/dev/null
  docker exec $N pkill nc || true
done
[ -z "$UDPMISS" ] || note "Engine misses host UDP listeners on:$UDPMISS (the /proc check is the only guard there)"
note "node C (no userland proxy) still lists published ports as listeners: the Engine keeps a bound socket per published port"
exit $FAILED
