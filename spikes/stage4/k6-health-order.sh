#!/usr/bin/env bash
# K6: healthcheck and restart fields in container inspect; does the Engine care about
# depends_on when containers are started one by one through the API?
source "$(dirname "$0")/lib.sh"; FAILED=0; trap cleanup EXIT; cleanup
P=fwprep-k6; D=$WORK/$P; fresh $P k6
dc $D up --no-start 2>&1 | tail -1
st() { docker inspect $P-$1-1 --format '{{.State.Status}}'; }
h()  { docker inspect $P-$1-1 --format '{{json .State.Health}}'; }
echo "== created, not started"
for s in db bad app sidecar; do echo "  $s: status=$(st $s) health=$(h $s)"; done
echo "  sidecar HostConfig.NetworkMode=$(docker inspect $P-sidecar-1 --format '{{.HostConfig.NetworkMode}}' | sed -E 's/[0-9a-f]{64}/<app container id>/')"
echo "== start in reverse dependency order with POST /containers/{id}/start"
start() { curl -s -o $WORK/k6-resp -w '%{http_code}' --unix-socket /var/run/docker.sock -X POST "http://localhost/containers/$P-$1-1/start"; }
r=$(start sidecar); echo "  sidecar (app not running): HTTP $r $(cat $WORK/k6-resp)"
[ "$r" != 204 ] && pass "network_mode service:x needs the target running (Engine enforces it)" || fail "sidecar started before app"
r=$(start app); echo "  app (db not started): HTTP $r"
[ "$r" = 204 ] && pass "depends_on (service_healthy) is not enforced by the Engine" || fail app
r=$(start sidecar); echo "  sidecar after app: HTTP $r"
start db >/dev/null; start bad >/dev/null
echo "  db right after start: health=$(h db | python3 -c 'import json,sys; print(json.load(sys.stdin)["Status"])')"
sleep 8
echo "== after 8 s"
for s in db bad; do echo "  $s: $(h $s | python3 -c '
import json,sys; d=json.load(sys.stdin); l=d["Log"][-1]
print("Status=%s FailingStreak=%s last={ExitCode:%s, Output:%r} log entries=%d" % (d["Status"], d["FailingStreak"], l["ExitCode"], l["Output"], len(d["Log"])))')"; done
echo "  app (no healthcheck): State.Health=$(h app)"
[ "$(docker inspect $P-db-1 --format '{{.State.Health.Status}}')" = healthy ] && pass "db healthy" || fail db
[ "$(docker inspect $P-bad-1 --format '{{.State.Health.Status}}')" = unhealthy ] && pass "bad unhealthy" || fail bad
[ "$(h app)" = null ] && pass "no healthcheck: State.Health absent (null)" || fail app-health
echo "  unhealthy container keeps running: $(st bad) (restart policies react to exit, not to health)"
echo "== restart policy fields"
for s in db bad app; do echo "  $s: $(docker inspect $P-$s-1 --format '{{json .HostConfig.RestartPolicy}} RestartCount={{.RestartCount}} Restarting={{.State.Restarting}}')"; done
echo "  healthcheck config: $(docker inspect $P-db-1 --format '{{json .Config.Healthcheck}}')"
docker run -d --name fwprep-k6-plain --restart always $BB sleep 60 >/dev/null
echo "  docker run --restart always: $(docker inspect fwprep-k6-plain --format '{{json .HostConfig.RestartPolicy}}')"
rm -f $WORK/k6-resp; dc $WORK -p $P down -v >/dev/null 2>&1 || true
exit $FAILED
