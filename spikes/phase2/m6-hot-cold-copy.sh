#!/usr/bin/env bash
# M6 - precopy while the stack runs (hot), stop with restart policy "no", final cold copy with
# --parent (only the differences travel), restore on the arrival node over the precopy with
# --delete (only the differences are written). restic 0.20.0 runs on the nodes as the service
# container would, against "rclone serve restic" on the spike network. Stage 6 snapshot layout.
source "$(dirname "$0")/lib.sh"; FAILED=0
ensure_nodes
docker rm -f $PFX-rclone >/dev/null 2>&1 || true; docker volume rm -f $PFX-dest >/dev/null 2>&1 || true
docker volume create $PFX-dest >/dev/null
docker run -d --name $PFX-rclone --network $NET -v $PFX-dest:/dest rclone/rclone:1.76.1 serve restic --addr :8080 /dest >/dev/null; sleep 2
IP=$(docker inspect $PFX-rclone --format "{{(index .NetworkSettings.Networks \"$NET\").IPAddress}}")   # nested containers have no spike DNS
for N in $A $B; do dx $N image inspect $RESTIC_IMG >/dev/null 2>&1 || to_node $N $RESTIC_IMG
  dx $N rm -f writer >/dev/null 2>&1 || true; dx $N volume rm -f app-data >/dev/null 2>&1 || true; done
nr() { local N=$1; shift; dx $N run --rm -i -e RESTIC_PASSWORD=$TEST_PW -e RESTIC_REPOSITORY=rest:http://$IP:8080/mig/ "$@"; }
summ() { grep '"message_type":"summary"' | python3 -I -c 'import json,sys; d=json.loads(sys.stdin.read()); print(json.dumps({k:d[k] for k in ("snapshot_id","files_new","files_changed","files_unmodified","data_added","total_bytes_processed","files_restored","files_skipped","files_deleted","bytes_restored","bytes_skipped") if k in d}))'; }
val() { python3 -I -c 'import json,sys; print(json.loads(sys.argv[1]).get(sys.argv[2], 0))' "$1" "$2"; }
nr $A $RESTIC_IMG init >/dev/null 2>&1
dx $A volume create app-data >/dev/null
dx $A run --rm -v app-data:/d $BB sh -c 'for i in $(seq 300); do head -c 100000 /dev/urandom > /d/f$i; done'
dx $A run -d --name writer --restart always -v app-data:/d $BB sh -c 'i=0; while true; do i=$((i+1)); echo line$i >> /d/log; head -c 100000 /dev/urandom > /d/f$((i % 300 + 1)); sleep 0.2; done' >/dev/null
sleep 3
echo "== 1. hot precopy on A, writer running"
s=$(nr $A -v app-data:/data/volumes/app-data:ro $RESTIC_IMG backup --json --host node-a --tag fw-stack=example,fw-kind=data,fw-copy=precopy /data | summ); note "$s"
S1=$(val "$s" snapshot_id); [ -n "$S1" ] && pass "hot copy written while the volume changes (marked fw-copy=precopy)" || fail "hot copy"
echo "== 2. arrival volume with Compose labels and a Ferryway label, filled from the precopy"
dx $B volume create --label com.docker.compose.project=example --label com.docker.compose.volume=data --label io.ferryway.migration=m-example app-data >/dev/null
s=$(nr $B -v app-data:/restore/target $RESTIC_IMG restore --json $S1:/data/volumes/app-data --target /restore/target --delete | summ); note "$s"
sleep 3
echo "== 3. source stopped (policy no first), final cold copy with --parent"
dx $A update --restart no writer >/dev/null; t0=$(date +%s%3N); dx $A stop -t 2 writer >/dev/null
s=$(nr $A -v app-data:/data/volumes/app-data:ro $RESTIC_IMG backup --json --host node-a --parent $S1 --tag fw-stack=example,fw-kind=data /data | summ); note "$s"
S2=$(val "$s" snapshot_id); added=$(val "$s" data_added); total=$(val "$s" total_bytes_processed)
[ "$added" -lt $((total / 3)) ] && pass "cold copy uploads only the differences: $added of $total bytes" || fail "cold copy added $added of $total"
echo "== 4. final restore on B over the precopy"
s=$(nr $B -v app-data:/restore/target $RESTIC_IMG restore --json $S2:/data/volumes/app-data --target /restore/target --delete | summ); note "$s"; t1=$(date +%s%3N)
[ "$(val "$s" bytes_skipped)" -gt "$(val "$s" bytes_restored)" ] && pass "restore over the precopy writes only the differences (bytes_skipped > bytes_restored)" || fail "restore rewrote everything"
note "stop -> final restore done: $((t1 - t0)) ms for 30 MB with this change rate"
hA=$(dx $A run --rm -v app-data:/d:ro $BB sh -c 'cd /d && find . -type f | sort | xargs sha256sum | sha256sum')
hB=$(dx $B run --rm -v app-data:/d:ro $BB sh -c 'cd /d && find . -type f | sort | xargs sha256sum | sha256sum')
[ "$hA" = "$hB" ] && pass "arrival volume identical to the stopped source (sha256 of every file)" || fail "content differs"
tags=$(nr $A $RESTIC_IMG snapshots --json --tag fw-stack=example,fw-kind=data | python3 -I -c 'import json,sys; print(len(json.load(sys.stdin)))')
[ "$tags" = 2 ] && pass "the stage 6 parent probe (fw-stack,fw-kind=data) also returns the precopy" || fail "parent probe sees $tags"
for N in $A $B; do dx $N rm -f writer >/dev/null 2>&1 || true; dx $N volume rm -f app-data >/dev/null; done
docker rm -f $PFX-rclone >/dev/null
exit $FAILED
