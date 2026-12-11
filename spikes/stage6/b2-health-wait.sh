#!/usr/bin/env bash
# B2: waiting for a stack after start. State.Running, Health.Status timeline, containers without
# healthcheck, crash loops under restart=always, stopping a container that Docker is restarting,
# restart policies after a manual stop, health events from the Engine API.
# The Docker daemon is never restarted here: daemon-restart behaviour is from the docs only.
source "$(dirname "$0")/lib.sh"; set +e; FAILED=0; trap cleanup EXIT; cleanup
snap() { docker inspect $1 --format '{{.State.Status}} running={{.State.Running}} restarting={{.State.Restarting}} restarts={{.RestartCount}} started={{.State.StartedAt}} health={{if .State.Health}}{{.State.Health.Status}}{{else}}-{{end}}'; }

echo "== 1. a manual stop keeps restart=always and unless-stopped containers stopped"
for pol in always unless-stopped on-failure; do
  docker run -d --name $PFX-b2-$pol --restart $pol $BB sh -c "trap 'exit 0' TERM; while :; do sleep 1; done" >/dev/null
done
sleep 11   # the docs: a policy acts only after the container has been up for 10 s
for pol in always unless-stopped on-failure; do api_post "/containers/$PFX-b2-$pol/stop?t=5" >/dev/null; done
sleep 15
for pol in always unless-stopped on-failure; do
  s=$(snap $PFX-b2-$pol); note "$pol, 15 s after stop: $s"
  case $s in exited*restarts=0*) pass "restart=$pol: stays stopped after POST /stop" ;; *) fail "restart=$pol restarted" ;; esac
done
note "daemon restart (docs, not tested): 'always' starts again, 'unless-stopped' stays stopped"

echo "== 2. crash loop under restart=always, no healthcheck (exit 1 after 2 s), sampled every 0.5 s"
docker run -d --name $PFX-b2-crash --restart always $BB sh -c 'sleep 2; exit 1' >/dev/null
: > $WORK/b2-crash.txt
for i in $(seq 1 40); do echo "$(( i * 500 )) ms $(snap $PFX-b2-crash)" >> $WORK/b2-crash.txt; sleep 0.5; done
awk '{print $3, $4, $5, $6}' $WORK/b2-crash.txt | uniq -c | sed 's/^/  /' | head -20
runs=$(grep -c 'running=true' $WORK/b2-crash.txt); rest=$(grep -c 'restarting=true' $WORK/b2-crash.txt)
note "samples: $runs with running=true, $rest with restarting=true, of 40; last restarts=$(docker inspect $PFX-b2-crash --format '{{.RestartCount}}')"
[ "$runs" -gt 0 ] && [ "$rest" -gt 0 ] && pass "a crash-looping container reads running=true between crashes: one reading is not enough" || fail "crash loop pattern"

echo "== 3. stop a container while Docker is restarting it"
for i in $(seq 1 60); do [ "$(docker inspect $PFX-b2-crash --format '{{.State.Restarting}}')" = true ] && break; sleep 0.2; done
note "before stop: $(snap $PFX-b2-crash)"
code=$(api_post "/containers/$PFX-b2-crash/stop?t=2"); note "POST /stop: HTTP $code"
sleep 10; s=$(snap $PFX-b2-crash); note "10 s later: $s"
case $s in exited*) pass "stop during Restarting ends the loop; it stays exited" ;; *) fail "still looping: $s" ;; esac

echo "== 4. health timeline: healthy after 4 s; unhealthy then healthy again"
docker run -d --name $PFX-b2-slow --health-cmd 'test -f /tmp/ok' --health-interval 1s --health-retries 2 --health-timeout 1s \
  --health-start-period 30s --health-start-interval 1s $BB sh -c 'sleep 4; touch /tmp/ok; sleep 300' >/dev/null
docker run -d --name $PFX-b2-sick --health-cmd 'test -f /tmp/ok' --health-interval 1s --health-retries 2 --health-timeout 1s \
  $BB sleep 300 >/dev/null
docker run -d --name $PFX-b2-plain $BB sleep 300 >/dev/null
: > $WORK/b2-health.txt
for i in $(seq 1 24); do
  [ $i = 14 ] && docker exec $PFX-b2-sick touch /tmp/ok
  echo "$(( i * 500 )) slow=$(docker inspect $PFX-b2-slow --format '{{.State.Health.Status}}') sick=$(docker inspect $PFX-b2-sick --format '{{.State.Health.Status}}') plain=$(docker inspect $PFX-b2-plain --format '{{.State.Running}}/{{if .State.Health}}{{.State.Health.Status}}{{else}}no-health{{end}}')" >> $WORK/b2-health.txt
  sleep 0.5
done
awk '{print $2, $3, $4}' $WORK/b2-health.txt | uniq -c | sed 's/^/  /'
grep -q 'slow=starting' $WORK/b2-health.txt && tail -1 $WORK/b2-health.txt | grep -q 'slow=healthy' && pass "starting -> healthy inside start_period" || fail slow
grep -q 'sick=unhealthy' $WORK/b2-health.txt && tail -1 $WORK/b2-health.txt | grep -q 'sick=healthy' && pass "unhealthy is not final: it turned healthy after the check passed" || fail sick
grep -q 'plain=true/no-health' $WORK/b2-health.txt && pass "no healthcheck: only State.Running is available" || fail plain
note "FailingStreak/Log of sick: $(docker inspect $PFX-b2-sick --format '{{.State.Health.FailingStreak}} entries={{len .State.Health.Log}}')"

echo "== 5. health_status events from GET /events"
docker rm -f $PFX-b2-slow >/dev/null
( curl -s --max-time 9 --unix-socket $SOCK -G "http://localhost/events" \
    --data-urlencode 'filters={"type":["container"],"event":["health_status"],"label":["fwprep5.check=b2"]}' > $WORK/b2-events.json ) &
sleep 0.5
docker run -d --name $PFX-b2-ev --label fwprep5.check=b2 --health-cmd 'test -f /tmp/ok' --health-interval 1s --health-retries 1 \
  --health-start-period 20s --health-start-interval 1s $BB sh -c 'sleep 3; touch /tmp/ok; sleep 2; rm /tmp/ok; sleep 300' >/dev/null
wait
python3 -c 'import json,sys
for l in open(sys.argv[1]):
    e=json.loads(l); print("  event: %s status=%r action=%r" % (e["Actor"]["Attributes"].get("name"), e.get("status"), e.get("Action")))' $WORK/b2-events.json
grep -q 'health_status: healthy' $WORK/b2-events.json && grep -q 'health_status: unhealthy' $WORK/b2-events.json \
  && pass "events stream health transitions (Action \"health_status: <status>\")" || fail "no health events"
exit $FAILED
