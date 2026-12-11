#!/usr/bin/env bash
# D1: rclone backends for each destination type, configured only from environment variables
# (no config file), with the "add destination" probe, free space (rclone about) and
# "rclone serve restic --append-only" on top of each backend.
# Usage: d1-backends.sh [kind...]   kinds: local smb sftp ftp ftpes ftps garage minio
source "$(dirname "$0")/lib.sh"
net_up; certs
KINDS=${*:-local smb sftp ftp ftpes ftps garage minio}
data_vol $PFX-d1-data 20

for k in $KINDS; do
  echo "=== $k"
  env_kind "$k"; mapfile -t E < "$WORK/env.$k"; root=$(root_of "$k")
  export RC_DOCKER_ARGS; RC_DOCKER_ARGS=$(kind_args "$k")
  # 1. Add-destination probe: write, read back, delete, check gone. Root created on demand.
  probe=ferryway-probe-$RANDOM   # no leading dot: vsftpd hides dot files from listings (tested)
  t0=$(date +%s.%N)
  if echo "probe-$k" | docker run -i --rm --name "$(uniq_name rc)" --network $NET $RC_DOCKER_ARGS "${E[@]}" $RCLONE_IMG --config "" -q rcat "DEST:$root/$probe" \
     && [ "$(rc "${E[@]}" -- -q cat "DEST:$root/$probe")" = "probe-$k" ] \
     && rc "${E[@]}" -- -q deletefile "DEST:$root/$probe" \
     && ! rc "${E[@]}" -- -q lsf "DEST:$root" | grep -x "$probe" >/dev/null; then
    pass "$k: probe write/read/delete in $(python3 -c "print(round($(date +%s.%N)-$t0,1))")s"
  else fail "$k: probe"; fi
  # 2. Free space.
  a=$(rc "${E[@]}" -- about "DEST:$root" --json 2>&1 | tr -d '\n ' ) || true
  case $a in *'"free"'*) pass "$k: about reports free space: $(echo "$a" | grep -o '"free":[0-9]*')" ;;
    *) note "$k: about not available: $(echo "$a" | sed 's/.*NOTICE://' | cut -c1-120)"; echo "INFO: $k about unsupported" ;; esac
  # 3. serve restic --append-only on <root>/repos, restic backup, delete refused.
  SERVE_DOCKER_ARGS=$RC_DOCKER_ARGS serve_up $PFX-d1-serve "$WORK/env.$k" :8080 "DEST:$root/repos"
  sleep 2
  R=rest:http://$PFX-d1-serve:8080/r1/
  if restic_c $R init -q && RESTIC_DOCKER_ARGS="-v $PFX-d1-data:/data:ro" restic_c $R backup -q /data >/dev/null; then
    pass "$k: restic init + backup through append-only serve"
  else fail "$k: restic through serve"; docker logs --tail 5 $PFX-d1-serve 2>&1 | mask; fi
  sid=$(restic_c $R snapshots --json -q | python3 -c 'import json,sys; print(json.load(sys.stdin)[0]["id"])')
  c=$(docker run --rm --name "$(uniq_name curl)" --network $NET $CURL_IMG -s -o /dev/null -w '%{http_code}' -X DELETE "http://$PFX-d1-serve:8080/r1/snapshots/$sid")
  [ "$c" = 403 ] && pass "$k: DELETE snapshot refused ($c)" || fail "$k: DELETE snapshot answered $c"
  restic_c $R forget -q "$sid" >/dev/null 2>&1 && fail "$k: forget allowed" || pass "$k: restic forget refused"
  restic_c $R check -q >/dev/null 2>&1 && pass "$k: restic check ok" || fail "$k: restic check"
  docker rm -f -v $PFX-d1-serve >/dev/null
  rc "${E[@]}" -- -q purge "DEST:$root" >/dev/null 2>&1 || true
done

echo "=== configuration without a config file, passwords"
smb_up
# a) --config "" : no file is read or written, no "config file not found" notice.
out=$(rc -e RCLONE_CONFIG_DEST_TYPE=local -- -v lsf DEST:/ 2>&1 >/dev/null) || true
echo "$out" | grep -qi 'config file' && fail "config notice: $out" || pass "--config \"\": no config file notice"
# b) password in clear (not obscured) in RCLONE_CONFIG_DEST_PASS
out=$(rc -e RCLONE_CONFIG_DEST_TYPE=smb -e RCLONE_CONFIG_DEST_HOST=$PFX-smb -e RCLONE_CONFIG_DEST_USER=fwtest \
       -e "RCLONE_CONFIG_DEST_PASS=$TEST_PW" -- --low-level-retries 1 --retries 1 lsf DEST:backup 2>&1) && r=ok || r=refused
note "clear password: $r: $(echo "$out" | tail -1 | sed 's/.*CRITICAL: //' | cut -c1-160)"
[ $r = refused ] && pass "smb: clear (not obscured) password refused" || fail "smb: clear password accepted"
# c) awkward password (comma, colon, quotes, dollar, space) obscured, through env
rc -e RCLONE_CONFIG_DEST_TYPE=smb -e RCLONE_CONFIG_DEST_HOST=$PFX-smb -e RCLONE_CONFIG_DEST_USER=fwtricky \
   -e "RCLONE_CONFIG_DEST_PASS=$(obscure "$TRICKY_PW")" -- -q lsf DEST:backup >/dev/null && pass "smb: password with , : \" \$ and space works obscured in env" || fail "tricky password"
# d) where the secret is visible: connection string vs environment
obs=$(obscure "$TEST_PW")
docker run -d --name $PFX-d1-cs --network $NET $RCLONE_IMG --config "" serve restic --append-only --addr :8080 \
  ":smb,host=$PFX-smb,user=fwtest,pass=$obs:backup" >/dev/null
mapfile -t E < <(env_smb); serve_up $PFX-d1-env <(printf '%s\n' "${E[@]}") :8080 DEST:backup
sleep 2
docker exec $PFX-d1-cs sh -c 'tr "\0" " " < /proc/1/cmdline' | grep -q "$obs" && pass "connection string: obscured password visible in the process command line (any local user, ps)" || fail "cmdline"
docker exec $PFX-d1-env sh -c 'tr "\0" " " < /proc/1/cmdline' | grep -q "$obs" && fail "env remote: password in cmdline" || pass "env remote: password not in the command line"
envpw=$(printf '%s\n' "${E[@]}" | sed -n 's/^RCLONE_CONFIG_DEST_PASS=//p')
envs=$(docker exec $PFX-d1-env sh -c 'tr "\0" "\n" < /proc/1/environ')
echo "$envs" | grep -qxF "RCLONE_CONFIG_DEST_PASS=$envpw" && pass "env remote: obscured password readable in /proc/<pid>/environ" || fail "environ"
docker exec $PFX-d1-env sh -c 'ls -l /proc/1/environ' | awk '{print "  environ mode: "$1, $3}'
r=$(docker run --rm --name "$(uniq_name obs)" $RCLONE_IMG reveal "$obs")
[ "$r" = "$TEST_PW" ] && pass "obscured value is reversible with 'rclone reveal' (obscuring is not encryption)" || fail "reveal"
docker rm -f -v $PFX-d1-cs $PFX-d1-env >/dev/null

echo "=== sftp host key"
sftp_up; mapfile -t E < <(env_sftp)
out=$(rc "${E[@]}" -- lsf DEST: 2>&1) || true
echo "$out" | grep -q 'No host key validation' && pass "sftp: unknown host key accepted by default (notice only)" || fail "sftp default"
f=/tmp/other-$RANDOM; docker exec $PFX-sftp sh -c "ssh-keygen -t ed25519 -f $f -N '' -q && cut -d' ' -f1-2 $f.pub" > "$WORK/wrong.pub"
out=$(rc "${E[@]}" -e "RCLONE_CONFIG_DEST_HOST_KEYS=$(cat "$WORK/wrong.pub")" -- --low-level-retries 1 --retries 1 lsf DEST: 2>&1) || true
echo "$out" | grep -q 'host key mismatch' && pass "sftp: host_keys with another key refused (host key mismatch)" || fail "sftp wrong key"
K=$(docker exec $PFX-sftp cut -d' ' -f1-2 /config/ssh_host_keys/ssh_host_ed25519_key.pub)
rc "${E[@]}" -e "RCLONE_CONFIG_DEST_HOST_KEYS=$K" -- -q lsf DEST: >/dev/null && pass "sftp: pinned host_keys (env) accepted" || fail "sftp pinned"
# Trust on first use needs a config file: rclone writes host_keys there only after a successful login.
mkdir -p "$WORK/pin"; printf '[DEST]\ntype = sftp\nhost = %s\nport = 2222\nuser = fwtest\npass = %s\n' $PFX-sftp "$(obscure $TEST_PW)" > "$WORK/pin/rclone.conf"
docker run --rm --name "$(uniq_name pin)" --network $NET -v "$WORK/pin":/pin $RCLONE_IMG --config /pin/rclone.conf -q lsf DEST: --sftp-pin-host-key >/dev/null
grep -q '^host_keys = ' "$WORK/pin/rclone.conf" && pass "sftp: --sftp-pin-host-key stores host_keys in the config file after login: $(grep '^host_keys' "$WORK/pin/rclone.conf" | cut -c1-40)..." || fail "pin"
rm -f "$WORK/pin/rclone.conf"
out=$(rc "${E[@]}" -e "RCLONE_CONFIG_DEST_HOST_KEYS=$K" -e RCLONE_CONFIG_DEST_SHELL_TYPE=none -- about DEST: --json 2>&1) || true
echo "$out" | grep -q '"free"' && pass "sftp: about works with shell_type=none (SFTP statvfs extension)" || note "sftp: about needs a shell"

[ "${FW_KEEP:-}" = 1 ] || cleanup
exit $FAILED
