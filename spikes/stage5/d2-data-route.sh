#!/usr/bin/env bash
# D2: one "rclone serve restic --append-only" per destination on a unix socket shared with
# Caddy; Caddy routes /repo/<destination>/<repository>/ with forward_auth (stub permission
# endpoint) on every request; restic as a node through mutual TLS. Covers per-operation
# permission, other node's repository (P9), delete/overwrite (P8), revocation during a
# backup (P3 data part), path tricks, a new destination without reload, throughput, and
# what an in-flight restic does when its rclone process restarts.
source "$(dirname "$0")/lib.sh"
net_up; certs
vol_owned $PFX-sock; vol_owned $PFX-destA; vol_owned $PFX-destB
rclone_dest_up $DEST_A $PFX-destA
proxy_up
printf '%s\n' -e RCLONE_CONFIG_DEST_TYPE=local > "$WORK/env.local"
cinit() { CENTRAL_DOCKER_ARGS="-v $1:/dest" central_restic "$WORK/env.local" "DEST:/dest/repos/$2" init -q >/dev/null; }
cinit $PFX-destA $REPO_A; cinit $PFX-destA $REPO_B
CA() { CENTRAL_DOCKER_ARGS="-v $PFX-destA:/dest" central_restic "$WORK/env.local" DEST:/dest/repos/$1 "${@:2}"; }
wait_lock() { local i; for i in $(seq 1 60); do [ "$(CA $1 list locks -q --no-lock 2>/dev/null | wc -l)" -gt 0 ] && return 0; sleep 1; done; return 1; }
U=https://$PFX-caddy:8443
g() { printf '{"fp":"%s","dest":"%s","repo":"%s","mode":"%s"}' "$(fp "$1")" "$2" "$3" "$4"; }
data_vol $PFX-d2-small 4
SMALL="-v $PFX-d2-small:/data:ro"

echo "=== unix socket of the destination's rclone"
note "socket mode and owner: $(docker run --rm --name "$(uniq_name st)" -v $PFX-sock:/s:ro $ALPINE_IMG stat -c '%A uid=%u' /s/$DEST_A.sock)"
sock_get() { docker run --rm --name "$(uniq_name sk)" -u "$1" -v $PFX-sock:/s $CURL_IMG -s -o /dev/null -w '%{http_code}' --unix-socket /s/$DEST_A.sock "$2"; }
c=$(sock_get 10002:10002 http://rclone/$REPO_A/config) || true
[ "$c" = 000 ] && pass "another uid (10002) cannot connect to the socket" || fail "uid 10002 got $c"
c=$(sock_get $APP_UID:$APP_UID http://rclone/$REPO_A/config) || true
[ "$c" = 200 ] && pass "uid $APP_UID (app and caddy) can (GET config $c)" || fail "uid $APP_UID got $c"
c=$(docker run --rm --name "$(uniq_name sk)" -u $APP_UID:$APP_UID -v $PFX-sock:/s $CURL_IMG -s -o /dev/null -w '%{http_code}' -I --unix-socket /s/$DEST_A.sock http://rclone/ferryway-ready-$RANDOM/config) || true
note "readiness probe: HEAD /<random>/config over the socket -> $c"

echo "=== identity and per-operation permission"
c=$(curl_node none -o /dev/null -w '%{http_code}' $U/repo/$DEST_A/$REPO_A/config) || true
[ "$c" = 403 ] && pass "no client certificate: 403" || fail "no cert: $c"
c=$(curl_node node-x -o /dev/null -w '%{http_code}' $U/repo/$DEST_A/$REPO_A/config) || c="tls-error"
[ "$c" != 200 ] && [ "$c" != 204 ] && pass "certificate from another CA refused ($c)" || fail "rogue cert: $c"
grants '[]'
restic_node node-a $DEST_A $REPO_A snapshots -q >/dev/null 2>&1 && fail "node-a reads without an operation" || pass "no operation in progress: node-a cannot read its own repository"
grants "[$(g node-a $DEST_A $REPO_A backup)]"
RESTIC_DOCKER_ARGS=$SMALL restic_node node-a $DEST_A $REPO_A backup -q /data >/dev/null && pass "backup operation: node-a backs up to its repository through Caddy" || fail "node-a backup"
restic_node node-a $DEST_A $REPO_B snapshots -q >/dev/null 2>&1 && fail "node-a reads REPO_B" || pass "P9: node-a refused on another stack's repository (same destination)"
grants "[$(g node-a $DEST_A $REPO_A backup),$(g node-b $DEST_A $REPO_B backup)]"
RESTIC_DOCKER_ARGS=$SMALL restic_node node-b $DEST_A $REPO_B backup -q /data >/dev/null && pass "node-b backs up to its own repository" || fail "node-b backup"
restic_node node-b $DEST_A $REPO_A snapshots -q >/dev/null 2>&1 && fail "node-b reads REPO_A" || pass "P9: node-b refused on node-a's repository"
fpb=$(fp node-b)
c=$(curl_node node-a -o /dev/null -w '%{http_code}' -H "X-Ferryway-Client-Fingerprint: $fpb" -H "X-Ferryway-Original-Uri: /repo/$DEST_A/$REPO_B/config" \
     -H "X-Ferryway-Proxy-Auth: forged" $U/repo/$DEST_A/$REPO_B/config) || true
[ "$c" = 403 ] && pass "forged identity/URI/secret headers from the client are dropped ($c)" || fail "spoofed headers: $c"

echo "=== P8: no delete, no overwrite"
sid=$(restic_node node-a $DEST_A $REPO_A snapshots --json -q | python3 -c 'import json,sys; print(json.load(sys.stdin)[0]["id"])')
c=$(curl_node node-a -o /dev/null -w '%{http_code}' -X DELETE $U/repo/$DEST_A/$REPO_A/snapshots/$sid) || true
[ "$c" = 403 ] && pass "P8: DELETE of a snapshot refused ($c, permission endpoint)" || fail "delete snapshot: $c"
restic_node node-a $DEST_A $REPO_A forget -q "$sid" >/dev/null 2>&1 && fail "forget allowed" || pass "P8: restic forget refused"
key=$(docker run --rm --name "$(uniq_name ls)" -v $PFX-destA:/d:ro $ALPINE_IMG ls /d/repos/$REPO_A/keys | head -1)
c=$(curl_node node-a -o /dev/null -w '%{http_code}' -X POST --data-binary 'x' $U/repo/$DEST_A/$REPO_A/keys/$key) || true
[ "$c" = 403 ] && pass "P8: POST over an existing key file refused ($c, append-only rclone: the permission endpoint allowed it)" || fail "overwrite: $c"
calls | grep -q "allow backup POST /repo/$DEST_A/$REPO_A/keys/$key" && note "permission endpoint allowed that POST; rclone --append-only refused it"
c=$(curl_node node-a -o /dev/null -w '%{http_code}' -X POST --data-binary 'x' "$U/repo/$DEST_A/$REPO_A/?create=true") || true
[ "$c" = 403 ] && pass "node cannot create a repository (?create=true) ($c)" || fail "create: $c"

echo "=== restore permission (read-only)"
grants "[$(g node-a $DEST_A $REPO_A restore)]"
RESTIC_DOCKER_ARGS="--tmpfs /restore" restic_node node-a $DEST_A $REPO_A restore latest --target /restore -q >/dev/null 2>&1 \
  && fail "restore with lock allowed" || pass "restore grant: restic restore with a lock refused (lock POST denied)"
RESTIC_DOCKER_ARGS="--tmpfs /restore" restic_node node-a $DEST_A $REPO_A --no-lock restore latest --target /restore -q >/dev/null \
  && pass "restore grant: restic --no-lock restore works" || fail "no-lock restore"
RESTIC_DOCKER_ARGS=$SMALL restic_node node-a $DEST_A $REPO_A backup -q /data >/dev/null 2>&1 && fail "backup with restore grant" || pass "restore grant: backup refused"

echo "=== path tricks (node-a holds a backup grant on REPO_A only)"
grants "[$(g node-a $DEST_A $REPO_A backup)]"
for p in "/repo/$DEST_A/$REPO_A/../$REPO_B/config" "/repo/$DEST_A/$REPO_A/%2e%2e/$REPO_B/config" \
         "/repo/$DEST_A/$REPO_A/%2E%2E%2F$REPO_B/config" "/repo/$DEST_A/$REPO_A//config" \
         "/repo/$DEST_A/$REPO_A/config?x=1" "/repo/$DEST_A/../$DEST_B/$REPO_A/config" "/repo/$DEST_A/$REPO_A/data/../../$REPO_B/config"; do
  c=$(curl_node node-a --path-as-is -o /dev/null -w '%{http_code}' "$U$p") || true
  [ "$c" = 403 ] || [ "$c" = 404 ] || [ "$c" = 400 ] && pass "path $p -> $c" || fail "path $p -> $c"
done
note "permission decisions for those paths:"; calls | grep -E '\.\.|%|//|\?' | sed 's/^/    /' | mask

echo "=== a new destination without reloading Caddy; a destination whose rclone is down"
rclone_dest_up $DEST_B $PFX-destB; sleep 1; cinit $PFX-destB $REPO_C
grants "[$(g node-a $DEST_B $REPO_C backup)]"
RESTIC_DOCKER_ARGS=$SMALL restic_node node-a $DEST_B $REPO_C backup -q /data >/dev/null && pass "new destination routed by the placeholder upstream, no reload" || fail "new destination"
docker stop -t 2 $PFX-rclone-$DEST_B >/dev/null
c=$(curl_node node-a -o /dev/null -w '%{http_code}' $U/repo/$DEST_B/$REPO_C/config) || true
note "rclone of the destination stopped: Caddy answers $c"; [ "$c" = 502 ] && pass "stopped rclone -> 502 (restic retries)" || fail "stopped rclone: $c"
docker start $PFX-rclone-$DEST_B >/dev/null; sleep 2
c=$(curl_node node-a -o /dev/null -w '%{http_code}' $U/repo/$DEST_B/$REPO_C/config) || true
[ "$c" = 200 ] && pass "after a graceful stop (SIGTERM) rclone starts again on the same socket path -> 200" || { fail "after restart: $c"; docker logs --tail 3 $PFX-rclone-$DEST_B; }

echo "=== revocation (operation ended) during a backup: P3 data part"
data_vol $PFX-d2-rev 200
grants "[$(g node-a $DEST_A $REPO_A backup)]"
docker run -d --name $PFX-d2-bg --network $NET -v "$WORK/certs":/certs:ro -v $PFX-d2-rev:/data:ro -e RESTIC_PASSWORD=$REPO_PW \
  -e RESTIC_REPOSITORY="rest:https://$PFX-caddy:8443/repo/$DEST_A/$REPO_A/" $RESTIC_IMG \
  --cacert /certs/ca.pem --tls-client-cert /certs/node-a.bundle.pem backup --limit-upload 4096 /data >/dev/null
wait_lock $REPO_A; sleep 3; grants '[]'; t0=$(date +%s)   # upload limited to 4 MiB/s: still running
rcode=$(timeout 300 docker wait $PFX-d2-bg || echo timeout)
note "restic exit code $rcode, $(( $(date +%s) - t0 ))s after the grant was removed; last lines:"; docker logs --tail 3 $PFX-d2-bg 2>&1 | cut -c1-150 | sed 's/^/    /'
[ "$rcode" != 0 ] && pass "backup stops once the operation's grant is gone" || fail "backup completed without grant"
docker rm -f -v $PFX-d2-bg >/dev/null
CENTRAL_DOCKER_ARGS="-v $PFX-destA:/dest" central_restic "$WORK/env.local" DEST:/dest/repos/$REPO_A list locks -q | wc -l | sed 's/^/  locks left by the stopped node: /'
CENTRAL_DOCKER_ARGS="-v $PFX-destA:/dest" central_restic "$WORK/env.local" DEST:/dest/repos/$REPO_A unlock --remove-all -q
CENTRAL_DOCKER_ARGS="-v $PFX-destA:/dest" central_restic "$WORK/env.local" DEST:/dest/repos/$REPO_A check -q >/dev/null \
  && pass "repository consistent after the interrupted backup (central unlock --remove-all, check)" || fail "check after revoke"

echo "=== throughput: restic -> rclone TCP directly vs restic -> Caddy (mTLS, forward_auth) -> unix socket"
data_vol $PFX-d2-big 200
REPO_S1=0193a5e0-2222-7000-8000-0000000000d1; REPO_S2=0193a5e0-2222-7000-8000-0000000000d2
cinit $PFX-destA $REPO_S1; cinit $PFX-destA $REPO_S2
grants "[$(g node-a $DEST_A $REPO_S2 backup)]"
before=$(calls | wc -l)
t0=$(date +%s.%N); RESTIC_DOCKER_ARGS="-v $PFX-d2-big:/data:ro" restic_c rest:http://$PFX-rclone-$DEST_A:8080/$REPO_S1/ backup -q /data >/dev/null; t1=$(date +%s.%N)
RESTIC_DOCKER_ARGS="-v $PFX-d2-big:/data:ro" restic_node node-a $DEST_A $REPO_S2 backup -q /data >/dev/null; t2=$(date +%s.%N)
d=$(python3 -c "print(round($t1-$t0,1))"); p=$(python3 -c "print(round($t2-$t1,1))")
pass "200 MB random: direct ${d}s, through Caddy ${p}s, permission calls $(( $(calls | wc -l) - before ))"

echo "=== rclone restarted (SIGKILL) while restic uploads: 3 trials"
grants "[$(g node-a $DEST_A $REPO_A backup)]"
ok=0; failed=0
for t in 1 2 3; do
  data_vol $PFX-d2-kill$t 120
  docker run -d --name $PFX-d2-bg --network $NET -v "$WORK/certs":/certs:ro -v $PFX-d2-kill$t:/data:ro -e RESTIC_PASSWORD=$REPO_PW \
    -e RESTIC_REPOSITORY="rest:https://$PFX-caddy:8443/repo/$DEST_A/$REPO_A/" $RESTIC_IMG \
    --cacert /certs/ca.pem --tls-client-cert /certs/node-a.bundle.pem backup --limit-upload 4096 /data >/dev/null
  wait_lock $REPO_A; sleep $((3 + 2*t))
  docker kill -s KILL $PFX-rclone-$DEST_A >/dev/null; sleep 5; docker start $PFX-rclone-$DEST_A >/dev/null; sleep 2
  if [ "$(docker inspect -f '{{.State.Running}}' $PFX-rclone-$DEST_A)" = false ]; then
    m=$(docker logs --tail 1 $PFX-rclone-$DEST_A 2>&1 | grep -o 'bind: address already in use' || true)
    [ $t = 1 ] && pass "after SIGKILL the socket file stays and the new rclone cannot listen (${m:-exited}): the supervisor must remove it first"
    docker run --rm --name "$(uniq_name rmsock)" -u $APP_UID -v $PFX-sock:/s $ALPINE_IMG unlink /s/$DEST_A.sock
    docker start $PFX-rclone-$DEST_A >/dev/null
  fi
  rcode=$(timeout 900 docker wait $PFX-d2-bg || echo timeout); lg=$(docker logs $PFX-d2-bg 2>&1)
  note "trial $t: killed $((3 + 2*t)) s into the upload, about 8 s down; restic exit $rcode, $(echo "$lg" | grep -c 'retrying after') retried requests; $(echo "$lg" | grep -E '^Fatal' | cut -c1-110)"
  [ "$rcode" = 0 ] && ok=$((ok+1)) || failed=$((failed+1))
  docker rm -f -v $PFX-d2-bg >/dev/null
  CA $REPO_A unlock --remove-all -q
done
docker logs $PFX-rclone-$DEST_A 2>&1 | grep -o 'file already exists, refusing to overwrite in append-only mode' | sort | uniq -c | sed 's/^/  rclone log: /'
pass "rclone restart during a backup: $ok of 3 backups survived, $failed failed"
partial=$(docker run --rm --name "$(uniq_name ls)" -v $PFX-destA:/d:ro $ALPINE_IMG sh -c "find /d -name '*.partial' | wc -l")
note "leftover *.partial files on the destination: $partial"
if out=$(CA $REPO_A check --read-data 2>&1); then pass "check --read-data after the restarts: no damage"; else fail "check --read-data after restarts"; fi
echo "$out" | grep -i -E 'additional files|not referenced|unused' | head -3 | cut -c1-160 | sed 's/^/  check: /' || true

[ "${FW_KEEP:-}" = 1 ] || cleanup
exit $FAILED
