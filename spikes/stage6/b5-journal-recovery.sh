#!/usr/bin/env bash
# B5: local journal on the agent's state volume. Atomic write (temp + fsync + rename + dir fsync),
# recovery at agent start after a docker kill during the copy (orphan service container still
# running) and after a simulated host reboot, at-most-once per operation id, torn-write test.
# The agent stand-in is journal/main.go, built with the Go toolchain of ./dev.
source "$(dirname "$0")/lib.sh"; set +e; FAILED=0; trap cleanup EXIT; cleanup
mkdir -p $WORK
dev_go 'cd spikes/stage6/journal && test -z "$(gofmt -l .)" && go vet ./... && go build -trimpath -o ../.work/journal .' \
  && pass "spike built with ./dev's Go toolchain (gofmt, vet clean)" || { fail build; exit 1; }
STATE=$PFX-b5-state; docker volume create $STATE >/dev/null
A=$PFX-b5-a; B=$PFX-b5-b; C=$PFX-b5-c
quick="trap 'exit 0' TERM; while :; do sleep 1; done"
docker run -d --name $A --restart no $BB sh -c "$quick" >/dev/null
docker run -d --name $B --restart always $BB sh -c "$quick" >/dev/null
docker run -d --name $C --restart no $BB sh -c "$quick" >/dev/null; docker stop -t 2 $C >/dev/null   # already stopped
# agent <op> <copy seconds> [limit]: the agent stand-in, detached, as the real agent runs
agent() {
  docker rm -f $PFX-b5-agent >/dev/null 2>&1
  docker run -d --name $PFX-b5-agent --read-only --restart unless-stopped -v $SOCK:$SOCK \
    -v $STATE:/state -v $WORK/journal:/fw/journal:ro -e FW_RUN_OP=$1 -e FW_COPY_SECONDS=$2 \
    -e FW_DOWNTIME_LIMIT=${3:-30m} -e "FW_CONTAINERS=$A $B $C" $BB /fw/journal agent >/dev/null
}
show() { docker run --rm --name $PFX-b5-show -v $STATE:/state:ro -v $WORK/journal:/fw/journal:ro $BB /fw/journal show; }
entry() { show | python3 -c 'import json,sys; e=[x for x in json.load(sys.stdin) if x["operation_id"]==sys.argv[1]]; print(json.dumps(e[0]) if e else "{}")' "$1"; }
field() { entry "$1" | python3 -c 'import json,sys; e=json.load(sys.stdin); print(e.get(sys.argv[1], ""))' "$2"; }
wait_state() { for i in $(seq 1 150); do [ "$(field $1 state)" = "$2" ] && return 0; sleep 0.2; done; return 1; }
states() { echo "a=$(st $A) b=$(st $B) c=$(st $C)"; }

echo "== 1. docker kill of the agent during the copy; service container still running"
agent op-1 120; wait_state op-1 copying; sleep 1
note "during copy: $(states), service $(st $PFX-b5-svc-op-1)"
python3 -c 'import json,sys; e=json.loads(sys.argv[1]); print("  journal before kill: state=%s containers=%s" % (e["state"], [(c["name"][-1], c["was_running"], c["stopped_by_agent"], c["restart_policy"]) for c in e["containers"]]))' "$(entry op-1)"
docker kill $PFX-b5-agent >/dev/null
note "after kill: agent $(st $PFX-b5-agent), service $(st $PFX-b5-svc-op-1), $(states)"
t0=$(now_ms); docker start $PFX-b5-agent >/dev/null; wait_state op-1 finished; t1=$(now_ms)
note "agent restarted, recovery took $((t1-t0)) ms (busybox sleep ignores SIGINT: SIGKILL after 15 s)"
note "after recovery: $(states), service container: $(docker inspect $PFX-b5-svc-op-1 >/dev/null 2>&1 && echo present || echo removed)"
entry op-1 | python3 -c 'import json,sys; e=json.load(sys.stdin); print("  outcome=%s detail=%s" % (e["outcome"], e["detail"])); [print("    %s %s" % (v["at"][11:23], v["what"].replace(sys.argv[1], "<pfx>-"))) for v in e["events"]]' "$PFX-"
[ "$(st $A)" = running ] && [ "$(st $B)" = running ] && [ "$(st $C)" = exited ] && pass "recovery restarted a and b, left c (stopped before) alone" || fail "recovery: $(states)"
docker inspect $PFX-b5-svc-op-1 >/dev/null 2>&1 && fail "orphan service container left" || pass "orphan service container stopped (SIGINT, 15 s, SIGKILL) and removed before the restart"
sleep 1; [ "$(docker logs $PFX-b5-agent 2>&1 | grep -c 'op-1 already in the journal')" = 1 ] && pass "same operation id on restart refused as duplicate (at most once)" || fail "duplicate not refused"

echo "== 2. simulated host reboot during the copy"
agent op-2 120; wait_state op-2 copying; sleep 1
docker kill $PFX-b5-agent $PFX-b5-svc-op-2 >/dev/null      # everything dies with the host
docker start $B >/dev/null                                 # at boot Docker starts restart=always containers itself
note "after 'boot', before the agent: $(states) (b started by Docker: restart=always)"
docker start $PFX-b5-agent >/dev/null; wait_state op-2 finished
entry op-2 | python3 -c 'import json,sys; e=json.load(sys.stdin); [print("    %s" % v["what"].replace(sys.argv[1], "<pfx>-")) for v in e["events"] if "restart" in v["what"] or "running" in v["what"] or "started" in v["what"] or "service" in v["what"]]' "$PFX-"
[ "$(st $A)" = running ] && [ "$(st $B)" = running ] && [ "$(st $C)" = exited ] && pass "after the reboot the agent restarted a; b was already running" || fail "reboot: $(states)"
docker inspect $PFX-b5-svc-op-2 >/dev/null 2>&1 && fail "exited service container left" || pass "exited service container removed"

echo "== 3. normal run, then the same id again"
agent op-3 2; wait_state op-3 finished
note "op-3 outcome=$(field op-3 outcome), $(states)"
[ "$(field op-3 outcome)" = succeeded ] && pass "normal backup: succeeded, stack running" || fail "op-3"
docker restart -t 1 $PFX-b5-agent >/dev/null; sleep 2
[ "$(docker logs $PFX-b5-agent 2>&1 | grep -c 'op-3 already in the journal')" -ge 1 ] && pass "op-3 resent after an agent restart: refused" || fail "op-3 duplicate"
docker rm -f $PFX-b5-agent >/dev/null

echo "== 4. torn-write test: docker kill during continuous journal rewrites (20 rounds)"
bad=0; temps=0
for i in $(seq 1 20); do
  docker run -d --name $PFX-b5-stress -v $STATE:/state -v $WORK/journal:/fw/journal:ro $BB /fw/journal stress >/dev/null
  sleep 0.$(( (RANDOM % 9) + 1 )); docker kill $PFX-b5-stress >/dev/null; docker rm $PFX-b5-stress >/dev/null
  out=$(docker run --rm --name $PFX-b5-check -v $STATE:/state -v $WORK/journal:/fw/journal:ro $BB /fw/journal check 2>&1)
  case $out in ok*) temps=$((temps + $(echo "$out" | sed 's/.*removed=//'))) ;; *) bad=$((bad+1)); note "round $i: $out" ;; esac
done
note "last: $out; stale temp files removed over 20 rounds: $temps"
[ $bad = 0 ] && pass "20 kills during rewrites: the journal always parsed (old or new content, never partial)" || fail "$bad corrupt reads"
note "docker kill keeps the page cache: this proves rename atomicity and recovery, not durability on power loss (fsync: documented, not tested)"
exit $FAILED
