#!/usr/bin/env bash
# D1b: explicit FTPS (vsftpd 3.0.5) with rclone 1.76.1: TLS 1.3 against TLS 1.2, default
# ciphers against "HIGH". 10 uploads of 4 MB each; a small probe file alone hides the failure.
source "$(dirname "$0")/lib.sh"
certs
NET=$PFX-net-ftps   # own network: the server answers to the name in the test certificate
docker network inspect $NET >/dev/null 2>&1 || docker network create $NET >/dev/null
run_case() { # run_case <label> <vsftpd extra> <disable_tls13>
  docker rm -f -v $PFX-ftpes >/dev/null 2>&1 || true
  FTP_EXTRA=$2 ftp_up $PFX-ftpes explicit
  local E ok=0 bad=0 i last=""; mapfile -t E < <(env_ftp $PFX-ftpes explicit)
  for i in $(seq 1 10); do
    if last=$(head -c 4000000 /dev/urandom | docker run -i --rm --name "$(uniq_name rc)" --network $NET \
         -v "$WORK/certs/ca.pem":/ca.pem:ro "${E[@]}" -e RCLONE_CONFIG_DEST_DISABLE_TLS13=$3 $RCLONE_IMG \
         --config "" --ca-cert /ca.pem -q --retries 1 --low-level-retries 1 rcat DEST:ferryway/f$i.bin 2>&1); then
      ok=$((ok+1)); else bad=$((bad+1)); fi
  done
  echo "$1: $ok ok, $bad failed${last:+; last error: $(echo "$last" | tail -1 | sed 's/.*: \(.*\)$/\1/' | cut -c1-90)}"
  echo "$ok $bad"
}
r=$(run_case "default ciphers, TLS 1.3" '' false | tee /dev/stderr | tail -1)
[ "${r#* }" -gt 0 ] && pass "TLS 1.3 to vsftpd: some 4 MB uploads fail (426 on the data channel)" || note "TLS 1.3: no failure this run"
r=$(run_case "default ciphers, TLS 1.2 only" '' true | tee /dev/stderr | tail -1)
[ "${r%% *}" = 0 ] && pass "TLS 1.2 against vsftpd's default cipher list: handshake refused" || fail "TLS 1.2 default ciphers: $r"
r=$(run_case "ssl_ciphers=HIGH, TLS 1.2 only" 'ssl_ciphers=HIGH\n' true | tee /dev/stderr | tail -1)
[ "$r" = "10 0" ] && pass "ssl_ciphers=HIGH + disable_tls13: 10/10 uploads" || fail "HIGH + TLS 1.2: $r"
docker rm -f -v $PFX-ftpes >/dev/null; docker network rm $NET >/dev/null
[ "${FW_KEEP:-}" = 1 ] || cleanup
exit $FAILED
