#!/usr/bin/env bash
# D4: maintenance by the central without append-only (forget by snapshot IDs, prune,
# check --read-data-subset, unlock --remove-all) on a repository that nodes reach through the
# long-lived append-only serve process; restic locks between a node session and the central;
# rclone's object cache (--cache-objects, default true) after the central pruned through
# another rclone process.
source "$(dirname "$0")/lib.sh"
net_up; certs
vol_owned $PFX-sock; vol_owned $PFX-destA
rclone_dest_up $DEST_A $PFX-destA          # default --cache-objects=true
proxy_up
printf '%s\n' -e RCLONE_CONFIG_DEST_TYPE=local > "$WORK/env.local"
export CENTRAL_DOCKER_ARGS="-v $PFX-destA:/dest"
C() { central_restic "$WORK/env.local" DEST:/dest/repos/$REPO_A "$@"; }
C init -q >/dev/null
grants "[{\"fp\":\"$(fp node-a)\",\"dest\":\"$DEST_A\",\"repo\":\"$REPO_A\",\"mode\":\"backup\"}]"
# Three node backups with different content (each adds unique data).
for i in 1 2 3; do
  docker volume rm -f $PFX-d4-v$i >/dev/null 2>&1 || true; data_vol $PFX-d4-v$i 30
  RESTIC_DOCKER_ARGS="-v $PFX-d4-v$i:/data:ro" restic_node node-a $DEST_A $REPO_A backup -q --tag n$i /data >/dev/null
done
mapfile -t IDS < <(C snapshots --json -q | python3 -c 'import json,sys; [print(s["id"]) for s in sorted(json.load(sys.stdin), key=lambda s: s["time"])]')
[ ${#IDS[@]} = 3 ] && pass "three node snapshots through the append-only route" || fail "snapshots: ${#IDS[@]}"

echo "=== forget by explicit IDs, prune, check (central, full access)"
C forget -q "${IDS[0]}" >/dev/null && [ "$(C snapshots --json -q | python3 -c 'import json,sys; print(len(json.load(sys.stdin)))')" = 2 ] \
  && pass "forget <id> removes exactly that snapshot" || fail "forget by id"
out=$(C prune 2>&1) && pass "prune: $(echo "$out" | grep -E -i 'remove|delete|repack|frees' | head -2 | tr -s ' \n' ' ' | cut -c1-120)" || fail "prune: $(echo "$out" | tail -2)"
C check -q --read-data-subset=1/8 >/dev/null && pass "check --read-data-subset=1/8" || fail "check 1/8"
C check -q --read-data-subset=5% >/dev/null && pass "check --read-data-subset=5%" || fail "check 5%"

echo "=== node backup after the central pruned through another rclone process (serve cache on)"
docker volume rm -f $PFX-d4-v4 >/dev/null 2>&1 || true; data_vol $PFX-d4-v4 30
if out=$(RESTIC_DOCKER_ARGS="-v $PFX-d4-v4:/data:ro -v $PFX-d4-v2:/data2:ro" restic_node node-a $DEST_A $REPO_A backup /data /data2 2>&1); then
  pass "node backup after prune succeeds with the long-lived serve process"
else fail "node backup after prune: $(echo "$out" | grep -i -E 'error|fatal' | head -2)"; fi
C check -q >/dev/null && pass "check after that backup: ok" || fail "check after post-prune backup"
docker logs $PFX-rclone-$DEST_A 2>&1 | grep -i -E 'error' | head -3 | sed 's/^/  rclone log: /' | cut -c1-160 || true

echo "=== locks: central maintenance while a node backup runs"
docker volume rm -f $PFX-d4-big >/dev/null 2>&1 || true; data_vol $PFX-d4-big 300
docker rm -f -v $PFX-d4-bg >/dev/null 2>&1 || true
docker run -d --name $PFX-d4-bg --network $NET -v "$WORK/certs":/certs:ro -v $PFX-d4-big:/data:ro -e RESTIC_PASSWORD=$REPO_PW \
  -e RESTIC_REPOSITORY="rest:https://$PFX-caddy:8443/repo/$DEST_A/$REPO_A/" $RESTIC_IMG \
  --cacert /certs/ca.pem --tls-client-cert /certs/node-a.bundle.pem backup --limit-upload 4096 /data >/dev/null
set +e
for i in $(seq 1 30); do lk=$(C list locks -q --no-lock 2>/dev/null | wc -l); [ "$lk" -gt 0 ] && break; sleep 1; done
note "locks held while the node backs up (upload limited to 4 MiB/s): $lk"
for cmd in "prune" "forget ${IDS[1]}" "check" "snapshots"; do
  t0=$(date +%s); out=$(C $cmd 2>&1); e=$?
  note "central '$cmd' during the node backup: exit $e after $(( $(date +%s) - t0 ))s $(echo "$out" | grep -i -o 'repository is already locked[^:]*' | head -1)"
done
t0=$(date +%s); C prune --retry-lock 5m >/dev/null 2>&1; e=$?
note "central 'prune --retry-lock 5m': exit $e after $(( $(date +%s) - t0 ))s; node backup exit $(docker wait $PFX-d4-bg)"
set -e
[ "$e" = 0 ] && pass "prune with --retry-lock waits for the node's lock and then runs" || fail "prune retry-lock"
docker rm -f -v $PFX-d4-bg >/dev/null

echo "=== locks: a stale exclusive lock of the central, and the node"
# A central maintenance command killed mid-way leaves an exclusive lock. To hold that lock long
# enough to kill the process, this one runs "check --read-data" (exclusive lock in 0.20.0, see
# above) over a throwaway full-access REST server with --limit-download 512 (KiB/s).
docker rm -f -v $PFX-d4-prune $PFX-d4-full >/dev/null 2>&1 || true
docker run -d --name $PFX-d4-full --network $NET -u $APP_UID:$APP_UID -v $PFX-destA:/dest -e RCLONE_CONFIG_DEST_TYPE=local \
  $RCLONE_IMG --config "" serve restic --addr :8080 DEST:/dest/repos >/dev/null; sleep 2
docker run -d --name $PFX-d4-prune --network $NET -e RESTIC_PASSWORD=$REPO_PW $RESTIC_IMG \
  -r rest:http://$PFX-d4-full:8080/$REPO_A/ --limit-download 512 check --read-data >/dev/null
for i in $(seq 1 30); do [ "$(C list locks -q --no-lock 2>/dev/null | wc -l)" -gt 0 ] && break; sleep 1; done
docker kill -s KILL $PFX-d4-prune >/dev/null 2>&1 || true; docker rm -f -v $PFX-d4-prune $PFX-d4-full >/dev/null 2>&1 || true
lk=$(C list locks -q --no-lock | wc -l); note "locks left by the killed central command: $lk"
if [ "$lk" -gt 0 ]; then
  set +e
  out=$(RESTIC_DOCKER_ARGS="-v $PFX-d4-v1:/data:ro" restic_node node-a $DEST_A $REPO_A backup -q /data 2>&1); e=$?
  set -e
  [ $e = 11 ] && pass "node backup against the central's stale exclusive lock: exit 11 ($(echo "$out" | grep -o 'already locked[^,]*' | head -1))" || note "node backup exit $e"
  grants '[]'
  restic_node node-a $DEST_A $REPO_A unlock --remove-all >/dev/null 2>&1 && fail "node removed locks without an operation" \
    || pass "without an operation the node cannot remove the central's lock (permission endpoint)"
  grants "[{\"fp\":\"$(fp node-a)\",\"dest\":\"$DEST_A\",\"repo\":\"$REPO_A\",\"mode\":\"backup\"}]"
  restic_node node-a $DEST_A $REPO_A unlock --remove-all >/dev/null 2>&1 && note "with a backup grant the node CAN remove any lock (append-only allows lock deletes): the central must never give a node a grant while it maintains the repository"
  C unlock --remove-all -q >/dev/null; C check -q >/dev/null && pass "central unlock --remove-all, then check: ok" || fail "check after unlock"
fi

[ "${FW_KEEP:-}" = 1 ] || cleanup
exit $FAILED
