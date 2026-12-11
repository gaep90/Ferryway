#!/usr/bin/env bash
# B1: stop/start order of a stack from the Compose depends_on label and network_mode, reverse
# StartedAt order when nothing is declared, docker stop timeout semantics (StopTimeout,
# StopSignal, SIGKILL), network_mode service:x constraint. Order computed by order.py.
source "$(dirname "$0")/lib.sh"; set +e; FAILED=0; trap cleanup EXIT; cleanup
P=$PFX-b1
ids() { docker ps -aq --filter label=com.docker.compose.project=$1; }
inspect_all() { docker inspect $(ids $1); }
# wait_for <container> <running|healthy> <timeout s>: poll every 0.2 s; prints elapsed ms or "timeout"
wait_for() {
  local t0; t0=$(now_ms)
  while :; do
    case $2 in
      running) [ "$(docker inspect $1 --format '{{.State.Running}}')" = true ] && break ;;
      healthy) [ "$(docker inspect $1 --format '{{if .State.Health}}{{.State.Health.Status}}{{end}}')" = healthy ] && break ;;
    esac
    [ $(( $(now_ms) - t0 )) -gt $(( $3 * 1000 )) ] && { echo timeout; return 1; }
    sleep 0.2
  done
  echo $(( $(now_ms) - t0 ))
}

echo "== 1. labels and StartedAt after compose up -d"
fresh b1 b1; dc $WORK/b1 -p $P up -d >/dev/null 2>&1
for c in $(ids $P); do docker inspect $c --format '  {{.Name}} {{.State.Status}} StartedAt={{.State.StartedAt}} depends_on="{{index .Config.Labels "com.docker.compose.depends_on"}}" NetworkMode={{.HostConfig.NetworkMode}} StopTimeout={{.Config.StopTimeout}} StopSignal={{.Config.StopSignal}}' | sed -E 's/[0-9a-f]{64}/<app id>/'; done | sort -k4
[ "$(docker inspect $P-sidecar-1 --format '{{index .Config.Labels "com.docker.compose.depends_on"}}')" = "app:service_started:true" ] \
  && pass "Compose records network_mode service:app as depends_on app:service_started:true" || fail "sidecar label"
docker create --name $PFX-b1-never $BB true >/dev/null
note "created, never started: StartedAt=$(docker inspect $PFX-b1-never --format '{{.State.StartedAt}}')"
docker rm $PFX-b1-never >/dev/null

echo "== 2. order computed from labels (order.py)"
inspect_all $P | python3 "$HERE/order.py" > $WORK/b1-order.json
python3 -c 'import json,sys; o=json.load(open(sys.argv[1])); [print("  %s: %s" % (k, o[k])) for k in ("stop","start","waits","not_running","warnings")]' $WORK/b1-order.json
python3 - $WORK/b1-order.json $P <<'PY' > $WORK/b1-check.txt
import json,sys
o=json.load(open(sys.argv[1])); p=sys.argv[2]; s=o["stop"]; i=lambda x: s.index(p+"-"+x+"-1")
ok = i("sidecar") < i("app") and i("worker") < i("app") and i("app") < i("db") and (p+"-init-1") not in s
print("OK" if ok else "BAD")
PY
grep -q OK $WORK/b1-check.txt && pass "stop: sidecar and worker before app, app before db; exited init left out" || fail "order"

echo "== 3. stop in that order through POST /containers/{id}/stop (no t: the container's StopTimeout or 10 s)"
for c in $(python3 -c 'import json,sys; print(" ".join(json.load(open(sys.argv[1]))["stop"]))' $WORK/b1-order.json); do
  t0=$(now_ms); code=$(api_post "/containers/$c/stop"); t1=$(now_ms)
  note "$c: HTTP $code in $((t1-t0)) ms, exit code $(exit_code $c)"
  echo "$c $((t1-t0)) $(exit_code $c)" >> $WORK/b1-stops.txt
done
read -r _ ms ec < <(grep -- "-worker-1 " $WORK/b1-stops.txt)
[ "$ms" -ge 2800 ] && [ "$ms" -lt 6000 ] && [ "$ec" = 137 ] && pass "SIGTERM ignored: SIGKILL after StopTimeout=3 (stop_grace_period), exit 137" || fail "worker stop $ms ms ec $ec"
read -r _ ms ec < <(grep -- "-app-1 " $WORK/b1-stops.txt)
[ "$ms" -lt 2500 ] && [ "$ec" = 0 ] && pass "app stopped by its StopSignal SIGINT (trap), exit 0" || fail "app stop"

echo "== 4. start in reverse order, waiting for the conditions"
t_all=$(now_ms)
for c in $(python3 -c 'import json,sys; print(" ".join(json.load(open(sys.argv[1]))["start"]))' $WORK/b1-order.json); do
  code=$(api_post "/containers/$c/start")
  w=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["waits"].get(sys.argv[2], ""))' $WORK/b1-order.json $c)
  if [ -n "$w" ]; then ms=$(wait_for $c $w 300); note "$c: HTTP $code, waited $w: $ms ms"; else note "$c: HTTP $code"; fi
done
bad=0; for c in $(python3 -c 'import json,sys; print(" ".join(json.load(open(sys.argv[1]))["start"]))' $WORK/b1-order.json); do
  [ "$(docker inspect $c --format '{{.State.Running}}')" = true ] || bad=1; done
[ $bad = 0 ] && pass "every container that was running is running again ($(( $(now_ms) - t_all )) ms incl. db health)" || fail "restart"
[ "$(st $P-init-1)" = exited ] && pass "one-shot init not started again" || fail "init"

echo "== 5. network_mode service:app: what if app stops while sidecar runs"
ifs() { docker exec $P-sidecar-1 sh -c 'grep -c : /proc/net/dev' 2>/dev/null; }
note "sidecar interfaces before: $(ifs)"
code=$(api_post "/containers/$P-app-1/stop?t=2"); note "stop app while sidecar runs: HTTP $code; sidecar $(st $P-sidecar-1), interfaces $(ifs)"
code=$(api_post "/containers/$P-app-1/start"); sleep 1
note "start app again: HTTP $code; sidecar $(st $P-sidecar-1), interfaces $(ifs) (eth0 gone: still in the old namespace)"
[ "$(ifs)" = 1 ] && pass "sidecar keeps a dead namespace (lo only) until restarted: stop it before app, start it after" || note "sidecar kept $(ifs) interfaces"
api_post "/containers/$P-sidecar-1/restart?t=1" >/dev/null; note "after sidecar restart: interfaces $(ifs)"

echo "== 6. stop with an explicit t overrides StopTimeout"
t0=$(now_ms); code=$(api_post "/containers/$P-worker-1/stop?t=1"); t1=$(now_ms)
note "worker stop?t=1: HTTP $code in $((t1-t0)) ms, exit $(exit_code $P-worker-1)"
[ $((t1-t0)) -lt 2500 ] && pass "t=1 overrides StopTimeout=3" || fail "t override"
code=$(api_post "/containers/$P-worker-1/stop"); note "stop of an already stopped container: HTTP $code (304 = not modified)"

echo "== 7. no depends_on: reverse StartedAt"
docker run -d --name $PFX-b1-first $BB sleep 300 >/dev/null; docker run -d --name $PFX-b1-second $BB sleep 300 >/dev/null
docker run -d --name $PFX-b1-third $BB sleep 300 >/dev/null
docker inspect $PFX-b1-third $PFX-b1-first $PFX-b1-second | python3 "$HERE/order.py" > $WORK/b1-plain.json
note "$(cat $WORK/b1-plain.json)"
[ "$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["stop"])' $WORK/b1-plain.json)" = "['$PFX-b1-third', '$PFX-b1-second', '$PFX-b1-first']" ] \
  && pass "without dependencies: stop in reverse StartedAt order" || fail "plain order"
docker restart -t 0 $PFX-b1-first >/dev/null
docker inspect $PFX-b1-third $PFX-b1-first $PFX-b1-second | python3 "$HERE/order.py" | python3 -c 'import json,sys; print("  after first was restarted by hand, stop order:", json.load(sys.stdin)["stop"])'
note "StartedAt reflects the latest start, not the original deployment order"
dc $WORK/b1 -p $P down -t 1 >/dev/null 2>&1
exit $FAILED
