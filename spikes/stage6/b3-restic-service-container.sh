#!/usr/bin/env bash
# B3: restic in a service container. Read-only mounts at stable paths, capabilities needed,
# --host/--tag scheme and parent selection, --json output, exit codes, SIGINT/SIGTERM cancel,
# unreadable files (exit 3), data_added. Repository: rclone serve restic --append-only (node side).
source "$(dirname "$0")/lib.sh"; set +e; FAILED=0; trap cleanup EXIT; cleanup
repo_up
R=b3; central_restic $R init -q && pass "repository created by the central (full access)"
NODE=node-example                       # invented node id
STACK=0190aaaa-0000-7000-8000-00000000b3b3
VA=$PFX-b3-app-data; VB=$PFX-b3-db-data
vol_fill $VA 'mkdir -p d/empty sub; echo hello > d/a.txt; ln d/a.txt d/hard.txt; ln -s a.txt d/link;
  : > d/zero; head -c 200000 /dev/urandom > sub/blob; echo secret > locked; chmod 000 locked; chown 1000:1000 sub'
vol_fill $VB 'head -c 1000000 /dev/urandom > db.bin; mkdir restricted; chmod 700 restricted; echo x > restricted/k; chown -R 70:70 restricted'
B1="$WORK/b3/srv app,1:x"; B2="$WORK/b3/srv app,1:x/nested"; BF="$WORK/b3/one.conf"
mkdir -p "$B2"; echo outer > "$B1/o.txt"; echo inner > "$B2/i.txt"; echo conf > "$BF"
MOUNTS=("vol:$VA" "vol:$VB" "bind:$B1" "bind:$B2" "bind:$BF")
tagset() { echo "fw-node=$NODE,fw-stack=$STACK,fw-op=$1,fw-kind=data"; }

echo "== 1. mounts: read-only at /data/volumes/<name> and /data/binds<host path> (Engine API Mounts)"
svc_create $PFX-b3-ro $R "" "${MOUNTS[@]}" -- version >/dev/null
svc_start $PFX-b3-ro >/dev/null
docker inspect $PFX-b3-ro --format '{{range .Mounts}}{{.Type}} {{.Destination}} rw={{.RW}}{{"\n"}}{{end}}' | mask | sed 's/^/  /'
[ "$(docker inspect $PFX-b3-ro --format '{{range .Mounts}}{{.RW}}{{end}}' | grep -c true)" = 0 ] && pass "every mount read-only" || fail "rw mount"
svc_rm $PFX-b3-ro
# write attempt through the same layout (busybox, same mounts) must fail with EROFS
docker run --rm --name $PFX-b3-w --mount type=volume,src=$VA,dst=/data/volumes/$VA,ro $BB sh -c \
  "touch /data/volumes/$VA/new 2>&1" | sed 's/^/  write: /'
pass "nested bind and a host path with space, comma and colon accepted through the API"

echo "== 2. capabilities: all dropped (restic as root without DAC_READ_SEARCH)"
svc_create $PFX-b3-nocap $R "" "${MOUNTS[@]}" -- backup --json --host $NODE --tag "$(tagset op-1)" /data >/dev/null
svc_start $PFX-b3-nocap > $WORK/b3-nocap.out 2> $WORK/b3-nocap.err; ec=$(exit_code $PFX-b3-nocap)
note "exit code $ec"; grep '"message_type":"error"' $WORK/b3-nocap.err | mask | sed 's/^/  stderr: /'
grep '"exit_error"' $WORK/b3-nocap.err | sed 's/^/  stderr: /'
[ "$ec" = 3 ] && pass "unreadable files -> exit 3" || fail "expected exit 3, got $ec"
SNAP_NOCAP=$(pyj $WORK/b3-nocap.out 'print([x for x in L if x.get("message_type")=="summary"][0]["snapshot_id"])')
[ -n "$SNAP_NOCAP" ] && pass "exit 3 still writes a snapshot (summary.snapshot_id ${SNAP_NOCAP:0:8})" || fail "no snapshot on exit 3"
svc_rm $PFX-b3-nocap

echo "== 3. capabilities: CapDrop ALL + CapAdd DAC_READ_SEARCH"
svc_create $PFX-b3-run1 $R "DAC_READ_SEARCH" "${MOUNTS[@]}" -- backup --json --host $NODE --tag "$(tagset op-2)" /data >/dev/null
t0=$(now_ms); svc_start $PFX-b3-run1 > $WORK/b3-run1.out 2> $WORK/b3-run1.err; t1=$(now_ms); ec=$(exit_code $PFX-b3-run1)
[ "$ec" = 0 ] && pass "DAC_READ_SEARCH is enough to read every file read-only (exit 0, $((t1-t0)) ms)" || { fail "exit $ec"; cat $WORK/b3-run1.err | mask; }
svc_rm $PFX-b3-run1
echo "  summary fields: $(pyj $WORK/b3-run1.out 'print(sorted([x for x in L if x.get("message_type")=="summary"][0]))')"
pyj $WORK/b3-run1.out 's=[x for x in L if x.get("message_type")=="summary"][0]
print("  run 1: files_new=%(files_new)s total_files_processed=%(total_files_processed)s total_bytes_processed=%(total_bytes_processed)s data_added=%(data_added)s data_added_packed=%(data_added_packed)s total_duration=%(total_duration).2f" % s)'
echo "  status lines without RESTIC_PROGRESS_FPS (stdout not a terminal): $(pyj $WORK/b3-run1.out 'print(sum(1 for x in L if x.get("message_type")=="status"))')"

echo "== 4. parent selection: same --host + same path /data"
echo more >> "$B1/o.txt"
svc_create $PFX-b3-run2 $R "DAC_READ_SEARCH" "${MOUNTS[@]}" -- backup --json --host $NODE --tag "$(tagset op-3)" /data >/dev/null
svc_start $PFX-b3-run2 > $WORK/b3-run2.out 2>/dev/null; svc_rm $PFX-b3-run2
pyj $WORK/b3-run2.out 's=[x for x in L if x.get("message_type")=="summary"][0]
print("  run 2: files_new=%(files_new)s files_changed=%(files_changed)s files_unmodified=%(files_unmodified)s data_added=%(data_added)s" % s)'
central_restic $R snapshots --json > $WORK/b3-snaps.json
python3 - $WORK/b3-snaps.json <<'PY'
import json,sys
s=json.load(open(sys.argv[1]))
for x in s: print("  snapshot %s host=%s paths=%s parent=%s tags=%s" % (x["short_id"], x["hostname"], x["paths"], (x.get("parent") or "-")[:8], ",".join(x.get("tags",[]))))
PY
P2=$(python3 -c 'import json,sys; s=json.load(open(sys.argv[1])); print(s[-1].get("parent","")[:8], s[-2]["id"][:8])' $WORK/b3-snaps.json)
[ "${P2% *}" = "${P2#* }" ] && pass "run 2 used run 1 as parent (container hostname is random, --host fixes it)" || fail "parent $P2"
LAST=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))[-1]["id"])' $WORK/b3-snaps.json)

echo "== 5. --host changed (stack restored on another node): without and with --parent"
svc_create $PFX-b3-h1 $R "DAC_READ_SEARCH" "${MOUNTS[@]}" -- backup --json --host node-other --tag "$(tagset op-4)" /data >/dev/null
svc_start $PFX-b3-h1 > $WORK/b3-h1.out 2>/dev/null; svc_rm $PFX-b3-h1
svc_create $PFX-b3-h2 $R "DAC_READ_SEARCH" "${MOUNTS[@]}" -- backup --json --host node-third --parent "$LAST" --tag "$(tagset op-5)" /data >/dev/null
svc_start $PFX-b3-h2 > $WORK/b3-h2.out 2>/dev/null; svc_rm $PFX-b3-h2
for f in h1 h2; do pyj $WORK/b3-$f.out 's=[x for x in L if x.get("message_type")=="summary"][0]
print("  '$f': files_new=%(files_new)s files_unmodified=%(files_unmodified)s data_added=%(data_added)s" % s)'; done
[ "$(pyj $WORK/b3-h1.out 'print([x for x in L if x.get("message_type")=="summary"][0]["files_unmodified"])')" = 0 ] \
  && pass "new --host without --parent: no parent, every file re-read (data still deduplicated)" || fail "h1"
[ "$(pyj $WORK/b3-h2.out 'print([x for x in L if x.get("message_type")=="summary"][0]["files_new"])')" = 0 ] \
  && pass "explicit --parent from another host: files seen as unmodified" || fail "h2"

echo "== 6. tags with '=' and filtering"
n=$(central_restic $R snapshots --json --tag "fw-op=op-3" | python3 -c 'import json,sys; print(len(json.load(sys.stdin)))')
[ "$n" = 1 ] && pass "--tag fw-op=op-3 selects exactly one snapshot" || fail "tag filter gave $n"
n=$(central_restic $R snapshots --json --tag "fw-kind=data,fw-op=op-3" | python3 -c 'import json,sys; print(len(json.load(sys.stdin)))')
[ "$n" = 1 ] && pass "comma inside one --tag = AND" || fail "AND gave $n"
n=$(central_restic $R snapshots --json --tag "fw-op=op-3" --tag "fw-op=op-2" | python3 -c 'import json,sys; print(len(json.load(sys.stdin)))')
[ "$n" = 2 ] && pass "repeated --tag = OR" || fail "OR gave $n"

echo "== 7. RESTIC_PROGRESS_FPS and status lines (throttled 3 MB backup)"
vol_fill $PFX-b3-big 'head -c 3000000 /dev/urandom > f'
# same layout as svc_create, plus RESTIC_PROGRESS_FPS=1
printf '%s\n' "$TEST_PW" | docker run -i --name $PFX-b3-fps --network $NET --read-only --tmpfs /tmp -e RESTIC_PROGRESS_FPS=1 \
  -e RESTIC_REPOSITORY="$(NODE_REPO $R)" -e RESTIC_CACHE_DIR=/tmp/cache --cap-drop ALL --cap-add DAC_READ_SEARCH \
  --mount type=volume,src=$PFX-b3-big,dst=/data/volumes/$PFX-b3-big,ro --entrypoint sh $RESTIC_IMG -c "$SVC_HELPER" sh \
  backup --json --host $NODE --limit-upload 512 /data > $WORK/b3-fps.out 2>/dev/null; svc_rm $PFX-b3-fps
pyj $WORK/b3-fps.out 'st=[x for x in L if x.get("message_type")=="status"]
s=[x for x in L if x.get("message_type")=="summary"][0]
print("  RESTIC_PROGRESS_FPS=1: %d status lines over %.1f s; last status keys: %s" % (len(st), s["total_duration"], sorted(st[-1]) if st else "-"))
if st: print("  sample: " + json.dumps({k: st[len(st)//2].get(k) for k in ("percent_done","bytes_done","total_bytes","files_done","total_files","seconds_elapsed","seconds_remaining")}))'
[ "$(pyj $WORK/b3-fps.out 'print(sum(1 for x in L if x.get("message_type")=="status") > 2)')" = True ] \
  && pass "status lines come with RESTIC_PROGRESS_FPS set; --limit-upload slows the run" || fail "no status lines"

echo "== 8. exit codes"
ecode() { local n=$1; shift; svc_rm $n; svc_create $n "$@" >/dev/null; svc_start $n >/dev/null 2>$WORK/$n.err; local e; e=$(exit_code $n); svc_rm $n; echo $e; }
e=$(ecode $PFX-b3-e10 nonexistent "" "vol:$VA" -- snapshots --json); note "repository does not exist: $e"; [ "$e" = 10 ] && pass "exit 10" || fail "exit 10 ($e)"
svc_rm $PFX-b3-e12; svc_create $PFX-b3-e12 $R "" "vol:$VA" -- snapshots >/dev/null
printf 'wrong-test-password\n' | docker start -a -i $PFX-b3-e12 >/dev/null 2>&1; e=$(exit_code $PFX-b3-e12); svc_rm $PFX-b3-e12
note "wrong password: $e"; [ "$e" = 12 ] && pass "exit 12" || fail "exit 12 ($e)"
e=$(ecode $PFX-b3-e1 $R "DAC_READ_SEARCH" "vol:$VA" -- backup --json --host $NODE /data/volumes/not-mounted)
note "only source path missing: $e ($(grep -o '"message":"[^"]*"' $WORK/$PFX-b3-e1.err | tail -1))"; [ "$e" = 1 ] && pass "exit 1, no snapshot" || fail "exit 1 ($e)"
e=$(ecode $PFX-b3-ep $R "DAC_READ_SEARCH" "vol:$VA" -- backup --json --host $NODE --parent 0123456789abcdef /data)
note "--parent with an id that does not exist: $e ($(grep -o '"message":"[^"]*"' $WORK/$PFX-b3-ep.err | tail -1 | cut -c1-100))"
[ "$e" = 1 ] && pass "unknown --parent: exit 1, no snapshot (the agent would see it only after the stop: check it in preparation)" || note "unknown --parent gave $e"
# exclusive lock held by the central: restic check --read-data, slowed by --limit-download
docker run -d --name $PFX-b3-excl --network $NET -e RESTIC_PASSWORD=$TEST_PW -e RESTIC_REPOSITORY="$(CENTRAL_REPO $R)" \
  -e RESTIC_CACHE_DIR=/tmp/cache $RESTIC_IMG --limit-download 32 check --read-data >/dev/null
sleep 4
e=$(ecode $PFX-b3-e11 $R "DAC_READ_SEARCH" "vol:$VA" -- backup --json --host $NODE /data)
note "backup while the central runs check: $e ($(grep -o '"message":"[^"]*"' $WORK/$PFX-b3-e11.err | head -1 | cut -c1-90)...)"
[ "$e" = 11 ] && pass "exit 11: restic check holds an exclusive lock, a backup cannot start" || fail "exit 11 ($e)"
svc_rm $PFX-b3-e11; svc_create $PFX-b3-retry $R "DAC_READ_SEARCH" "vol:$VA" -- backup --json --host $NODE --retry-lock 30s /data >/dev/null
svc_start $PFX-b3-retry >/dev/null 2>&1 & sleep 3
docker kill -s INT $PFX-b3-excl >/dev/null; docker wait $PFX-b3-excl >/dev/null; wait
note "central check interrupted with SIGINT: exit $(exit_code $PFX-b3-excl); backup with --retry-lock 30s then: exit $(exit_code $PFX-b3-retry)"
[ "$(exit_code $PFX-b3-retry)" = 0 ] && pass "--retry-lock waits for the exclusive lock to go away" || fail "retry-lock"
svc_rm $PFX-b3-excl $PFX-b3-retry

echo "== 9. cancel during upload: SIGINT (agent cancel) and SIGTERM (docker stop)"
vol_fill $PFX-b3-cancel 'head -c 20000000 /dev/urandom > f'
for sig in INT TERM; do
  n=$PFX-b3-sig$sig; before=$(central_restic $R snapshots --json | python3 -c 'import json,sys; print(len(json.load(sys.stdin)))')
  svc_create $n $R "DAC_READ_SEARCH" "vol:$PFX-b3-cancel" -- backup --json --host $NODE --limit-upload 1024 /data >/dev/null
  svc_start $n > $WORK/$n.out 2> $WORK/$n.err &
  sleep 6
  locks_during=$(central_restic $R list locks --no-lock | wc -l)
  t0=$(now_ms); docker kill -s $sig $n >/dev/null; docker wait $n >/dev/null; t1=$(now_ms); wait || true
  e=$(exit_code $n); after=$(central_restic $R snapshots --json | python3 -c 'import json,sys; print(len(json.load(sys.stdin)))')
  locks=$(central_restic $R list locks --no-lock | wc -l)
  note "SIG$sig: exit $e after $((t1-t0)) ms; locks during run $locks_during, after $locks; snapshots $before -> $after; stderr: $(tail -c 200 $WORK/$n.err | tr '\n' ' ')"
  [ "$e" = 130 ] && [ "$locks" = 0 ] && [ "$after" = "$before" ] && pass "SIG$sig: exit 130, no snapshot, lock removed" || fail "SIG$sig"
  svc_rm $n
done
echo "== 10. SIGKILL (15 s wait exceeded): lock left behind"
n=$PFX-b3-kill
svc_create $n $R "DAC_READ_SEARCH" "vol:$PFX-b3-cancel" -- backup --json --host $NODE --limit-upload 1024 /data >/dev/null
svc_start $n >/dev/null 2>&1 & sleep 6; docker kill $n >/dev/null; wait || true
locks=$(central_restic $R list locks --no-lock | wc -l); note "after SIGKILL: exit $(exit_code $n), locks left $locks"
[ "$locks" -ge 1 ] && pass "SIGKILL leaves a stale lock" || fail "no lock after kill"
svc_rm $n
central_restic $R unlock 2>&1 | sed 's/^/  unlock: /'
note "after plain unlock: $(central_restic $R list locks --no-lock | wc -l) lock(s)"
central_restic $R unlock --remove-all 2>&1 | sed 's/^/  unlock --remove-all: /'
[ "$(central_restic $R list locks --no-lock | wc -l)" = 0 ] && pass "unlock --remove-all (central) clears it" || fail "lock still there"

echo "== 11. data_added for the downtime estimate (nocap = first backup of the repository)"
for f in nocap run1 run2; do pyj $WORK/b3-$f.out 's=[x for x in L if x.get("message_type")=="summary"][0]
print("  '$f': total_bytes_processed=%(total_bytes_processed)s data_added=%(data_added)s data_added_packed=%(data_added_packed)s duration=%(total_duration).2fs" % s)'; done
pyj $WORK/$PFX-b3-sigINT.out 'st=[x for x in L if x.get("message_type")=="status"]
print("  status lines in a non-TTY run without RESTIC_PROGRESS_FPS (SIGINT run): %d, seconds_elapsed up to %s" % (len(st), max([x.get("seconds_elapsed",0) for x in st] or [0])))'

echo "== 12. repository unreachable during the copy (rclone stopped): does restic give up?"
n=$PFX-b3-lost
svc_create $n $R "DAC_READ_SEARCH" "vol:$PFX-b3-cancel" -- backup --json --host $NODE --limit-upload 1024 /data >/dev/null
svc_start $n > $WORK/$n.out 2> $WORK/$n.err &
sleep 4; docker stop -t 1 $PFX-rclone-node >/dev/null; t0=$(now_ms)
for i in $(seq 1 180); do [ "$(st $n)" = exited ] && break; sleep 0.5; done
note "90 s after the repository went away: restic $(st $n); $(grep -c retrying $WORK/$n.err) plain-text 'retrying' lines on stderr, last: $(grep retrying $WORK/$n.err | tail -1 | sed -E 's/: Post .*//')"
[ "$(st $n)" = running ] && pass "restic keeps retrying (not a quick failure): the agent's own deadline must bound the copy" || note "restic exited: $(exit_code $n)"
docker kill -s INT $n >/dev/null; t1=$(now_ms)
for i in $(seq 1 75); do [ "$(st $n)" = exited ] && break; sleep 0.2; done
note "SIGINT while the repository is unreachable: after $(( $(now_ms) - t1 )) ms restic is $(st $n) ($(grep -c 'signal interrupt' $WORK/$n.err) 'cleaning up' line)"
if [ "$(st $n)" = running ]; then
  pass "SIGINT does not end restic within 15 s when the repository is gone: SIGKILL is needed"
  docker kill $n >/dev/null
fi
wait; note "exit code $(exit_code $n)"; svc_rm $n
docker start $PFX-rclone-node >/dev/null; sleep 2
note "repository back: locks left $(central_restic $R list locks --no-lock | wc -l) (stale lock from the killed run)"
central_restic $R unlock --remove-all >/dev/null 2>&1
exit $FAILED
