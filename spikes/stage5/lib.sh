#!/usr/bin/env bash
# Shared helpers for the stage 5 checks (destinations and data path).
# All names and values are invented test data; passwords are throwaway test values.
# Every Docker object created here is named "fwprep5-s5-*" (another check job on this host uses "fwprep5-s6-*"); cleanup removes only those names.
set -euo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
WORK=$HERE/.work                     # certificates, configs, stub state (small files only)
PFX=fwprep5-s5
NET=$PFX-net
RESTIC_IMG=restic/restic:0.20.0
RCLONE_IMG=rclone/rclone:1.76.1
CADDY_IMG=caddy:2.11.9
ALPINE_IMG=alpine:3.22
PY_IMG=python:3.13-alpine
CURL_IMG=curlimages/curl:8.17.0
SFTP_IMG=linuxserver/openssh-server:10.3_p1-r2-ls246
GARAGE_IMG=dxflrs/garage:v2.6.0
# Alpine 3.22 packages installed at container start (no image build), exact versions:
SAMBA_PKG=samba=4.21.9-r1
VSFTPD_PKG=vsftpd=3.0.5-r2
# MinIO: the upstream project no longer publishes images (minio/minio is gone from Docker Hub,
# quay.io/minio/minio has no manifest; checked 2026-12-10). Tested with the community fork
# "Silo" image, which keeps MinIO's S3 API, entrypoint and variables. Pinned by tag and digest.
MINIO_IMG=pgsty/minio:RELEASE.2026-08-04T00-00-00Z@sha256:b6bfe7239bfc83fb90d31612d9704d86039dd714f7904b3f1ad68f211e602372

# Throwaway test credentials (never real secrets). The tricky one has , : " $ and a space.
TEST_PW=test-only-password
TRICKY_PW='test only,pw:"x"$HOME'
REPO_PW=4T5d6r5Xl7LAI8wSspMj_T_pf22KPVjSgCiYvsw2B3Q   # key-derivation test vector, fake key
FTP_USER=fwtest
S3_USER=fwtest-admin
S3_PW=test-only-s3-secret

FAILED=0
pass() { echo "PASS: $*"; }
fail() { echo "FAIL: $*"; FAILED=1; }
note() { echo "  $*"; }
mask() { sed -e "s#$WORK#<work>#g" -e "s#$HERE#<spike>#g"; }   # never print host paths
uniq_name() { echo "$PFX-$1-$$-$RANDOM"; }

net_up() { docker network inspect $NET >/dev/null 2>&1 || docker network create $NET >/dev/null; }

# Remove only fwprep5-s5-* containers, volumes, networks, plus the work dir. No image is removed.
cleanup() {
  local c
  c=$(docker ps -a --format '{{.Names}}' | grep "^$PFX-" || true)
  [ -n "$c" ] && docker rm -f -v $c >/dev/null 2>&1 || true
  c=$(docker volume ls -q | grep "^$PFX-" || true); [ -n "$c" ] && docker volume rm $c >/dev/null 2>&1 || true
  c=$(docker network ls --format '{{.Name}}' | grep "^$PFX-" || true); [ -n "$c" ] && docker network rm $c >/dev/null 2>&1 || true
  if [ -d "$WORK" ]; then
    docker run --rm --name "$(uniq_name rm)" -v "$HERE:/h" $ALPINE_IMG rm -rf /h/.work >/dev/null 2>&1 || true
  fi
}

# ------------------------------------------------------------------ rclone and restic clients
# rc <env-args...> -- <rclone args...> : one-shot rclone on the test network, no config file.
rc() {
  local envs=()
  while [ $# -gt 0 ] && [ "$1" != -- ]; do envs+=("$1"); shift; done
  shift
  docker run --rm --name "$(uniq_name rc)" --network $NET ${RC_DOCKER_ARGS:-} "${envs[@]}" \
    $RCLONE_IMG --config "" "$@"
}
obscure() { docker run --rm --name "$(uniq_name obs)" $RCLONE_IMG obscure "$1"; }

# restic_c <repo> <args...> ; extra docker args via RESTIC_DOCKER_ARGS
restic_c() {
  local repo=$1; shift
  docker run --rm --name "$(uniq_name restic)" --network $NET ${RESTIC_DOCKER_ARGS:-} \
    -e RESTIC_PASSWORD="${RPW:-$REPO_PW}" -e RESTIC_REPOSITORY="$repo" $RESTIC_IMG "$@"
}

# Volume with test data: data_vol <name> <MB> (random content, 4 files + small tree)
data_vol() {
  docker volume create "$1" >/dev/null
  docker run --rm --name "$(uniq_name fill)" -v "$1":/v $ALPINE_IMG sh -c "
    mkdir -p /v/tree/a /v/tree/b; n=\$(( $2 / 4 )); [ \$n -lt 1 ] && n=1
    for i in 1 2 3 4; do head -c \$((n*1048576)) /dev/urandom > /v/f\$i; done
    for i in 1 2 3 4 5 6 7 8; do echo file-\$i > /v/tree/a/t\$i; echo other-\$i > /v/tree/b/u\$i; done"
}

# ------------------------------------------------------------------ test PKI
# CA, Caddy server cert, two node client certs, a cert from another CA, FTP server cert.
certs() {
  [ -f "$WORK/certs/ca.pem" ] && return 0
  mkdir -p "$WORK/certs"
  docker run --rm --name "$(uniq_name pki)" -u "$(id -u):$(id -g)" -v "$WORK/certs":/o -w /o \
    --entrypoint sh alpine/openssl:3.5.4 -c '
    set -e
    ca() { openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -keyout $1.key -out $1.pem -days 7 -subj "/CN=$1" 2>/dev/null; }
    leaf() { openssl req -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -keyout $1.key -out $1.csr -subj "/CN=$1" 2>/dev/null
      printf "%s\n" "$3" > $1.ext
      openssl x509 -req -in $1.csr -CA $2.pem -CAkey $2.key -CAcreateserial -out $1.pem -days 7 -extfile $1.ext 2>/dev/null
      cat $1.pem $1.key > $1.bundle.pem; rm $1.csr $1.ext; }
    ca ca; ca rogue
    leaf caddy ca "subjectAltName=DNS:fwprep5-s5-caddy
extendedKeyUsage=serverAuth"
    leaf ftp ca "subjectAltName=DNS:fwprep5-s5-ftpes,DNS:fwprep5-s5-ftps
extendedKeyUsage=serverAuth"
    leaf node-a ca "extendedKeyUsage=clientAuth"
    leaf node-b ca "extendedKeyUsage=clientAuth"
    leaf node-x rogue "extendedKeyUsage=clientAuth"
    for n in node-a node-b node-x; do openssl x509 -in $n.pem -outform DER | openssl dgst -sha256 -r | cut -d" " -f1 > $n.fp; done
    chmod 644 *'
}

# ------------------------------------------------------------------ destination servers
wait_port() { # wait_port <host> <port> [tries]
  local i
  for i in $(seq 1 "${3:-90}"); do
    docker run --rm --name "$(uniq_name wait)" --network $NET $ALPINE_IMG nc -z -w 1 "$1" "$2" >/dev/null 2>&1 && return 0
    sleep 1
  done
  echo "timeout waiting for $1:$2" >&2; return 1
}

smb_up() { # users: fwtest ($TEST_PW) and fwtricky ($TRICKY_PW, with , : " $ and a space)
  docker inspect $PFX-smb >/dev/null 2>&1 && return 0
  docker run -d --init --name $PFX-smb --network $NET -e PW="$TEST_PW" -e PW2="$TRICKY_PW" $ALPINE_IMG sh -c '
    apk add -q --no-cache '"$SAMBA_PKG"' >/dev/null
    for u in fwtest fwtricky; do adduser -D -H $u; done
    printf "%s\n%s\n" "$PW" "$PW" | smbpasswd -a -s fwtest >/dev/null
    printf "%s\n%s\n" "$PW2" "$PW2" | smbpasswd -a -s fwtricky >/dev/null
    mkdir -p /share && chmod 777 /share
    printf "[global]\n server role = standalone server\n map to guest = never\n server min protocol = SMB2_10\n log level = 1\n[backup]\n path = /share\n read only = no\n valid users = fwtest fwtricky\n" > /etc/samba/smb.conf
    exec smbd --foreground --no-process-group --debug-stdout' >/dev/null
  wait_port $PFX-smb 445
}

sftp_up() {
  docker inspect $PFX-sftp >/dev/null 2>&1 && return 0
  docker run -d --name $PFX-sftp --network $NET -e PUID=1000 -e PGID=1000 -e USER_NAME=fwtest \
    -e USER_PASSWORD="$TEST_PW" -e PASSWORD_ACCESS=true $SFTP_IMG >/dev/null
  wait_port $PFX-sftp 2222
  sleep 3
}

# ftp_up <name> <mode: plain|explicit|implicit>; FTP_EXTRA='opt=value\n' adds vsftpd options
ftp_up() {
  local name=$1 mode=$2 tls port=21
  docker inspect "$name" >/dev/null 2>&1 && return 0
  certs
  case $mode in
    plain) tls='' ;;
    explicit) tls="${FTP_EXTRA:-}"'ssl_enable=YES\nforce_local_logins_ssl=YES\nforce_local_data_ssl=YES\nrsa_cert_file=/certs/ftp.pem\nrsa_private_key_file=/certs/ftp.key' ;;
    implicit) tls="${FTP_EXTRA:-}"'ssl_enable=YES\nimplicit_ssl=YES\nlisten_port=990\nforce_local_logins_ssl=YES\nforce_local_data_ssl=YES\nrsa_cert_file=/certs/ftp.pem\nrsa_private_key_file=/certs/ftp.key'; port=990 ;;
  esac
  # vsftpd 3.0.5 run as PID 1 exits with 139 shortly after the first login session ends
  # (tested); --init (tini as PID 1) avoids it. isolate=NO: no namespaces needed.
  docker run -d --init --name "$name" --network $NET -v "$WORK/certs":/certs:ro $ALPINE_IMG sh -c "apk add -q --no-cache $VSFTPD_PKG >/dev/null; adduser -D $FTP_USER; echo $FTP_USER:$TEST_PW | chpasswd; printf 'listen=YES\nbackground=NO\nanonymous_enable=NO\nlocal_enable=YES\nwrite_enable=YES\nchroot_local_user=YES\nallow_writeable_chroot=YES\nseccomp_sandbox=NO\nisolate=NO\nisolate_network=NO\npasv_min_port=21100\npasv_max_port=21120\n$tls\n' > /etc/vsftpd/vsftpd.conf; exec vsftpd /etc/vsftpd/vsftpd.conf" >/dev/null
  wait_port "$name" $port
}

minio_up() {
  docker inspect $PFX-minio >/dev/null 2>&1 && return 0
  docker run -d --name $PFX-minio --network $NET -e MINIO_ROOT_USER=$S3_USER -e MINIO_ROOT_PASSWORD=$S3_PW \
    $MINIO_IMG server /tmp/data >/dev/null
  wait_port $PFX-minio 9000
  local e; mapfile -t e < <(env_minio); rc "${e[@]}" -- -q mkdir DEST:$PFX-bucket
}

garage_up() { # prints nothing; key id and secret go to $WORK/garage.key ("id secret")
  docker inspect $PFX-garage >/dev/null 2>&1 && return 0
  mkdir -p "$WORK/garage"
  local secret; secret=$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')
  cat > "$WORK/garage/garage.toml" <<EOF
metadata_dir = "/tmp/meta"
data_dir = "/tmp/data"
db_engine = "sqlite"
replication_factor = 1
rpc_bind_addr = "[::]:3901"
rpc_public_addr = "127.0.0.1:3901"
rpc_secret = "$secret"
[s3_api]
s3_region = "garage"
api_bind_addr = "[::]:3900"
root_domain = ".s3.garage.example.test"
EOF
  docker run -d --name $PFX-garage --network $NET -v "$WORK/garage/garage.toml":/etc/garage.toml:ro $GARAGE_IMG >/dev/null
  wait_port $PFX-garage 3900
  local id i; g() { docker exec $PFX-garage /garage "$@" 2>/dev/null; }
  for i in $(seq 1 30); do id=$(g status 2>/dev/null | awk '/NO ROLE ASSIGNED/{print $1; exit}') && [ -n "$id" ] && break; sleep 1; done
  g layout assign -z dc1 -c 1G "$id" >/dev/null
  g layout apply --version 1 >/dev/null
  g bucket create fwprep5-s5-bucket >/dev/null
  g key create fwprep5-s5-key > "$WORK/garage/key.txt"
  g bucket allow --read --write --owner fwprep5-s5-bucket --key fwprep5-s5-key >/dev/null
  awk -F': *' '/Key ID/{id=$2} /Secret key/{s=$2} END{print id, s}' "$WORK/garage/key.txt" | tr -d '\r' > "$WORK/garage.key"
}

# ------------------------------------------------------------------ rclone remotes from env
# Every destination is one remote named DEST, configured only with environment variables
# (RCLONE_CONFIG_DEST_*), never with a config file. env_<type> print "-e K=V" lines.
env_local() { printf '%s\n' -e RCLONE_CONFIG_DEST_TYPE=local; }
env_smb() { printf '%s\n' -e RCLONE_CONFIG_DEST_TYPE=smb -e RCLONE_CONFIG_DEST_HOST=$PFX-smb \
  -e RCLONE_CONFIG_DEST_USER=fwtest -e "RCLONE_CONFIG_DEST_PASS=$(obscure "$TEST_PW")"; }
env_sftp() { printf '%s\n' -e RCLONE_CONFIG_DEST_TYPE=sftp -e RCLONE_CONFIG_DEST_HOST=$PFX-sftp \
  -e RCLONE_CONFIG_DEST_PORT=2222 -e RCLONE_CONFIG_DEST_USER=fwtest \
  -e "RCLONE_CONFIG_DEST_PASS=$(obscure "$TEST_PW")" -e RCLONE_CONFIG_DEST_SHELL_TYPE=none \
  ${SFTP_HOST_KEYS:+-e "RCLONE_CONFIG_DEST_HOST_KEYS=$SFTP_HOST_KEYS"}; }
env_ftp() { # env_ftp <host> <plain|explicit|implicit>
  local h=$1 m=$2
  printf '%s\n' -e RCLONE_CONFIG_DEST_TYPE=ftp -e RCLONE_CONFIG_DEST_HOST=$h -e RCLONE_CONFIG_DEST_USER=$FTP_USER \
    -e "RCLONE_CONFIG_DEST_PASS=$(obscure "$TEST_PW")"
  case $m in
    explicit) printf '%s\n' -e RCLONE_CONFIG_DEST_EXPLICIT_TLS=true ;;
    implicit) printf '%s\n' -e RCLONE_CONFIG_DEST_TLS=true -e RCLONE_CONFIG_DEST_PORT=990 ;;
  esac
}
env_minio() { printf '%s\n' -e RCLONE_CONFIG_DEST_TYPE=s3 -e RCLONE_CONFIG_DEST_PROVIDER=Minio \
  -e RCLONE_CONFIG_DEST_ENDPOINT=http://$PFX-minio:9000 -e RCLONE_CONFIG_DEST_ACCESS_KEY_ID=$S3_USER \
  -e RCLONE_CONFIG_DEST_SECRET_ACCESS_KEY=$S3_PW -e RCLONE_CONFIG_DEST_REGION=us-east-1; }
env_garage() { local k; read -r -a k < "$WORK/garage.key"
  printf '%s\n' -e RCLONE_CONFIG_DEST_TYPE=s3 -e RCLONE_CONFIG_DEST_PROVIDER=Other \
  -e RCLONE_CONFIG_DEST_ENDPOINT=http://$PFX-garage:3900 -e RCLONE_CONFIG_DEST_ACCESS_KEY_ID=${k[0]} \
  -e RCLONE_CONFIG_DEST_SECRET_ACCESS_KEY=${k[1]} -e RCLONE_CONFIG_DEST_REGION=garage \
  -e RCLONE_CONFIG_DEST_FORCE_PATH_STYLE=true; }
# Root path inside the remote for each destination kind.
root_of() { case $1 in local) echo /dest ;; smb) echo backup/ferryway ;; sftp) echo ferryway ;;
  ftp*) echo ferryway ;; minio|garage) echo fwprep5-s5-bucket/ferryway ;; esac; }

# serve_up <container-name> <env-file-of-lines> <addr> <remote-path> [extra rclone args...]
# Long-lived "rclone serve restic --append-only" with the remote from env, no config file.
serve_up() {
  local name=$1 envf=$2 addr=$3 path=$4; shift 4
  local envs=(); mapfile -t envs < "$envf"
  docker rm -f -v "$name" >/dev/null 2>&1 || true
  docker run -d --name "$name" --network $NET ${SERVE_DOCKER_ARGS:-} "${envs[@]}" $RCLONE_IMG --config "" \
    serve restic --append-only --addr "$addr" "$@" "$path" >/dev/null
}

# ------------------------------------------------------------------ data path (D2-D4)
# Invented ids: destinations and repositories are UUIDs, as in the catalog.
DEST_A=0193a5e0-0000-7000-8000-00000000000a
DEST_B=0193a5e0-0000-7000-8000-00000000000b
REPO_A=0193a5e0-1111-7000-8000-0000000000a1   # a stack of node-a, on DEST_A
REPO_B=0193a5e0-1111-7000-8000-0000000000b1   # a stack of node-b, on DEST_A
REPO_C=0193a5e0-1111-7000-8000-0000000000c1   # a stack of node-a, on DEST_B
APP_UID=10001                                   # same ids as app and caddy in deploy/central

# Shared volumes: rclone sockets (app <-> caddy), stub state, one local destination per dest.
vol_owned() { docker volume create "$1" >/dev/null; docker run --rm --name "$(uniq_name chown)" -v "$1":/v $ALPINE_IMG chown $APP_UID:$APP_UID /v; }

# rclone_dest_up <dest-uuid> <dest-volume> [extra serve args]: one serve process per destination,
# as uid 10001, listening on /run/ferryway/rclone/<dest>.sock and (baseline only) TCP :8080.
rclone_dest_up() {
  local d=$1 v=$2; shift 2
  docker rm -f -v "$PFX-rclone-$d" >/dev/null 2>&1 || true
  docker run -d --name "$PFX-rclone-$d" --network $NET -u $APP_UID:$APP_UID -v $PFX-sock:/run/ferryway/rclone \
    -v "$v":/dest -e RCLONE_CONFIG_DEST_TYPE=local $RCLONE_IMG --config "" \
    serve restic --append-only --addr "unix:///run/ferryway/rclone/$d.sock" --addr :8080 "$@" DEST:/dest/repos >/dev/null
}

grants() { # grants '<json list>'  (replaces the stub's "operations in progress")
  printf '%s\n' "$1" | docker run -i --rm --name "$(uniq_name g)" -v $PFX-authz:/state $ALPINE_IMG sh -c 'cat > /state/grants.json'
}
fp() { cat "$WORK/certs/$1.fp"; }
calls() { docker run --rm --name "$(uniq_name c)" -v $PFX-authz:/state:ro $ALPINE_IMG cat /state/calls 2>/dev/null || true; }

proxy_up() { # caddy + stub, TLS files in .work/caddy (mounted where deploy/central expects them)
  certs; mkdir -p "$WORK/caddy"
  cp "$WORK/certs/caddy.pem" "$WORK/caddy/server.pem"; cp "$WORK/certs/caddy.key" "$WORK/caddy/server.key"
  cp "$WORK/certs/ca.pem" "$WORK/caddy/ca.pem"
  head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n' > "$WORK/caddy/proxy.secret"
  chmod 644 "$WORK/caddy"/*
  docker volume create $PFX-authz >/dev/null
  docker run --rm --name "$(uniq_name s)" -v $PFX-authz:/state -v "$WORK/caddy/proxy.secret":/s:ro $ALPINE_IMG sh -c 'cp /s /state/proxy.secret; : > /state/calls; echo "[]" > /state/grants.json; chmod 666 /state/*'
  docker rm -f -v $PFX-authz $PFX-caddy >/dev/null 2>&1 || true
  docker run -d --name $PFX-authz --network $NET -v $PFX-authz:/state -v "$HERE/proxy/authz_stub.py":/a.py:ro $PY_IMG python /a.py >/dev/null
  docker run -d --name $PFX-caddy --network $NET -u $APP_UID:$APP_UID -e FW_AUTHZ_UPSTREAM=$PFX-authz:9000 \
    -v "$HERE/proxy/Caddyfile":/etc/caddy/Caddyfile:ro -v "$WORK/caddy":/etc/ferryway/agent-endpoint:ro \
    -v $PFX-sock:/run/ferryway/rclone $CADDY_IMG >/dev/null
  wait_port $PFX-caddy 8443
}

# restic as a node, through Caddy with a client certificate:
# restic_node <node> <dest> <repo> <args...>   (RESTIC_DOCKER_ARGS for extra docker args)
restic_node() { local n=$1 d=$2 r=$3; shift 3
  docker run --rm --name "$(uniq_name node)" --network $NET -v "$WORK/certs":/certs:ro ${RESTIC_DOCKER_ARGS:-} \
    -e RESTIC_PASSWORD="${RPW:-$REPO_PW}" -e RESTIC_REPOSITORY="rest:https://$PFX-caddy:8443/repo/$d/$r/" $RESTIC_IMG \
    --cacert /certs/ca.pem --tls-client-cert /certs/$n.bundle.pem "$@"; }
curl_node() { local n=$1; shift   # curl_node <node|none> <curl args...>
  local c=(); [ "$n" != none ] && c=(--cert /certs/$n.pem --key /certs/$n.key)
  docker run --rm --name "$(uniq_name curl)" --network $NET -v "$WORK/certs":/certs:ro $CURL_IMG -s --cacert /certs/ca.pem "${c[@]}" "$@"; }

# The central's own restic: "restic -r rclone:DEST:<path>" spawns "rclone serve restic --stdio"
# (no listening socket, full access). The rclone binary comes from the pinned rclone image.
rclone_bin() {
  docker volume inspect $PFX-bin >/dev/null 2>&1 && return 0
  docker volume create $PFX-bin >/dev/null
  docker run --rm --name "$(uniq_name bin)" -v $PFX-bin:/o --entrypoint cp $RCLONE_IMG /usr/local/bin/rclone /o/rclone
}
# central_restic <env-file> <remote:path> <args...>   (CENTRAL_DOCKER_ARGS for volumes)
central_restic() {
  local envf=$1 path=$2; shift 2; local envs=(); mapfile -t envs < "$envf"; rclone_bin
  docker run --rm --name "$(uniq_name central)" --network $NET -u $APP_UID:$APP_UID -e HOME=/tmp -v $PFX-bin:/opt/rclone:ro ${CENTRAL_DOCKER_ARGS:-} \
    "${envs[@]}" -e RCLONE_CONFIG=notfound -e RESTIC_PASSWORD="${RPW:-$REPO_PW}" $RESTIC_IMG \
    -o rclone.program=/opt/rclone/rclone -r "rclone:$path" "$@"
}

# ------------------------------------------------------------------ destination kinds (D1, D3)
# env_kind <kind> -> "-e K=V" lines in $WORK/env.<kind>
env_kind() {
  case $1 in
    local) env_local ;; smb) smb_up; env_smb ;;
    sftp) sftp_up; SFTP_HOST_KEYS=$(docker exec $PFX-sftp cut -d' ' -f1-2 /config/ssh_host_keys/ssh_host_ed25519_key.pub) env_sftp ;;
    ftp) ftp_up $PFX-ftp plain; env_ftp $PFX-ftp plain ;;
    # FTPS: vsftpd with modern ciphers and rclone limited to TLS 1.2 (see d1b-ftps-tls13.sh).
    ftpes) FTP_EXTRA='ssl_ciphers=HIGH\n' ftp_up $PFX-ftpes explicit; env_ftp $PFX-ftpes explicit
           printf '%s\n' -e RCLONE_CA_CERT=/certs/ca.pem -e RCLONE_CONFIG_DEST_DISABLE_TLS13=true ;;
    ftps) FTP_EXTRA='ssl_ciphers=HIGH\n' ftp_up $PFX-ftps implicit; env_ftp $PFX-ftps implicit
          printf '%s\n' -e RCLONE_CA_CERT=/certs/ca.pem -e RCLONE_CONFIG_DEST_DISABLE_TLS13=true ;;
    garage) garage_up; env_garage ;;
    minio) minio_up; env_minio ;;
  esac > "$WORK/env.$1"
}
# Docker args every rclone of a kind needs (local: the destination volume; ftps: the CA file).
kind_args() { case $1 in local) echo "-v $PFX-d1-local:/dest" ;; ftpes|ftps) echo "-v $WORK/certs/ca.pem:/certs/ca.pem:ro" ;; esac; }

