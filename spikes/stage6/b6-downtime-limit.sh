#!/usr/bin/env bash
# B6: downtime limit. Stop the stack, run restic (slowed with --limit-upload), interrupt it at
# the deadline (SIGINT, at most 15 s, then SIGKILL), restart the stack, wait for health, and
# measure the real downtime. Then a full run, to see what the interrupted run left reusable.
source "$(dirname "$0")/lib.sh"; set +e; FAILED=0; trap cleanup EXIT; cleanup
LIMIT_S=${LIMIT_S:-8}                    # stands in for the 30-minute default
repo_up; R=b6; central_restic $R init -q
DATA=$PFX-b6-data
vol_fill $DATA 'head -c 30000000 /dev/urandom > big.bin; echo x > small.txt'
DB=$PFX-b6-db; APP=$PFX-b6-app
docker run -d --name $DB -v $DATA:/var/lib/db --health-cmd 'test -f /tmp/ok' --health-interval 1s --health-retries 3 \
  --health-start-period 30s --health-start-interval 1s $BB sh -c "trap 'exit 0' TERM; sleep 2; touch /tmp/ok; while :; do sleep 1; done" >/dev/null
docker run -d --name $APP $BB sh -c "trap 'exit 0' TERM; while :; do sleep 1; done" >/dev/null
for i in $(seq 1 50); do [ "$(docker inspect $DB --format '{{.State.Health.Status}}')" = healthy ] && break; sleep 0.2; done
snaps() { central_restic $R snapshots --json | python3 -c 'import json,sys; print(len(json.load(sys.stdin)))'; }

echo "== 1. backup with a downtime limit of ${LIMIT_S} s (upload limited to 1 MiB/s for 30 MB)"
T0=$(now_ms); DEADLINE=$(( T0 + LIMIT_S * 1000 ))
api_post "/containers/$APP/stop" >/dev/null; api_post "/containers/$DB/stop" >/dev/null; T_STOPPED=$(now_ms)
svc_create $PFX-b6-svc $R DAC_READ_SEARCH "vol:$DATA" -- backup --json --host node-example --limit-upload 1024 \
  --tag fw-op=op-1,fw-kind=data /data >/dev/null
svc_start $PFX-b6-svc > $WORK/b6-1.out 2> $WORK/b6-1.err &
while [ "$(now_ms)" -lt $DEADLINE ] && [ "$(st $PFX-b6-svc)" != exited ]; do sleep 0.1; done   # created -> running -> exited
T_INT=$(now_ms); docker kill -s INT $PFX-b6-svc >/dev/null
for i in $(seq 1 150); do [ "$(docker inspect $PFX-b6-svc --format '{{.State.Running}}')" = false ] && break; sleep 0.1; done
[ "$(docker inspect $PFX-b6-svc --format '{{.State.Running}}')" = true ] && { docker kill $PFX-b6-svc >/dev/null; note "SIGKILL after 15 s"; }
wait; T_EXIT=$(now_ms); ec=$(exit_code $PFX-b6-svc); svc_rm $PFX-b6-svc
api_post "/containers/$DB/start" >/dev/null
for i in $(seq 1 1500); do [ "$(docker inspect $DB --format '{{.State.Health.Status}}')" = healthy ] && break; sleep 0.2; done
api_post "/containers/$APP/start" >/dev/null
for i in $(seq 1 1500); do [ "$(docker inspect $APP --format '{{.State.Running}}')" = true ] && break; sleep 0.2; done
T_UP=$(now_ms)
pyj $WORK/b6-1.out 'st=[x for x in L if x.get("message_type")=="status"]
print("  last progress before the interrupt: bytes_done=%s of %s" % (st[-1].get("bytes_done") if st else "-", st[-1].get("total_bytes") if st else "-"))'
note "stop ${T_STOPPED}-${T0}: $((T_STOPPED-T0)) ms | copy until deadline: $((T_INT-T_STOPPED)) ms | restic exit after SIGINT: $((T_EXIT-T_INT)) ms (code $ec) | start + health: $((T_UP-T_EXIT)) ms" | sed -E 's/stop [0-9]+-[0-9]+:/stop:/'
DOWN=$((T_UP-T0)); note "real downtime: $DOWN ms for a limit of $((LIMIT_S*1000)) ms (overrun $((DOWN - LIMIT_S*1000)) ms)"
[ "$ec" = 130 ] && pass "restic interrupted at the deadline: exit 130" || fail "exit $ec"
[ "$(snaps)" = 0 ] && pass "no snapshot from the interrupted run" || fail "snapshot written"
[ "$(central_restic $R list locks --no-lock | wc -l)" = 0 ] && pass "no lock left" || fail "lock left"
[ "$(st $APP)" = running ] && [ "$(docker inspect $DB --format '{{.State.Health.Status}}')" = healthy ] && pass "stack back up and healthy" || fail "stack not back"
[ $DOWN -lt $(( LIMIT_S * 1000 + 15000 + 10000 )) ] && pass "downtime = limit + interrupt + start/health (bounded)" || fail "downtime $DOWN"

echo "== 2. full run without limits: what the interrupted run left behind"
central_restic $R list packs --no-lock | wc -l | sed 's/^/  packs in the repository after the interrupted run: /'
central_restic $R list index --no-lock | wc -l | sed 's/^/  index files after the interrupted run: /'
svc_create $PFX-b6-full $R DAC_READ_SEARCH "vol:$DATA" -- backup --json --host node-example /data >/dev/null
svc_start $PFX-b6-full > $WORK/b6-2.out 2>/dev/null; svc_rm $PFX-b6-full
pyj $WORK/b6-2.out 's=[x for x in L if x.get("message_type")=="summary"][0]
print("  full run: total_bytes_processed=%(total_bytes_processed)s data_added=%(data_added)s data_added_packed=%(data_added_packed)s duration=%(total_duration).1fs" % s)
print("  throughput for an estimate: %.1f MB/s (local, unthrottled; not a benchmark)" % (s["total_bytes_processed"]/s["total_duration"]/1e6))'
added=$(pyj $WORK/b6-2.out 'print([x for x in L if x.get("message_type")=="summary"][0]["data_added"])')
[ "$added" -ge 29000000 ] && pass "nothing reused: data uploaded before the first index flush is sent again (stage 0 C4)" || note "data_added $added: part reused"
exit $FAILED
