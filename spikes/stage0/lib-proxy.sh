# Bring up rclone + auth stub + echo + proxy (nginx|caddy) on the test network.
D=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
CERTS=$D/.certs
proxy_up() { # proxy_up nginx|caddy
  rclone_up
  docker rm -f fw-s0-auth fw-s0-echo fw-s0-proxy >/dev/null 2>&1 || true
  docker volume rm fw-s0-authstate >/dev/null 2>&1 || true
  docker run -d --name fw-s0-auth --network $NET -v $D/proxy/auth_stub.py:/a.py:ro -v fw-s0-authstate:/state \
    python:3.13-alpine python /a.py >/dev/null
  docker run -d --name fw-s0-echo --network $NET jmalloc/echo-server:v0.3.7 >/dev/null
  if [ "$1" = nginx ]; then
    docker run -d --name fw-s0-proxy --network $NET -v $D/proxy/nginx.conf:/etc/nginx/nginx.conf:ro -v $CERTS:/certs:ro nginx:1.31.11-alpine >/dev/null
  else
    docker run -d --name fw-s0-proxy --network $NET -v $D/proxy/Caddyfile:/etc/caddy/Caddyfile:ro -v $CERTS:/certs:ro caddy:2.11.9 >/dev/null
  fi
  sleep 3
}
proxy_down() { docker rm -f fw-s0-auth fw-s0-echo fw-s0-proxy >/dev/null 2>&1 || true; rclone_down; docker volume rm fw-s0-authstate fw-s0-dest >/dev/null 2>&1 || true; }
# restic through the proxy with a client cert: restic_tls <node> <repo-path> <args...>
restic_tls() { local node=$1 path=$2; shift 2
  docker run --rm --network $NET -v $CERTS:/certs:ro ${RESTIC_DOCKER_ARGS:-} -e RESTIC_PASSWORD=$TEST_PW \
    -e RESTIC_REPOSITORY=rest:https://fw-s0-proxy:8443/$path/ $RESTIC_IMG \
    --cacert /certs/test-ca.pem --tls-client-cert /certs/$node.bundle.pem "$@"; }
curl_tls() { docker run --rm --network $NET -v $CERTS:/certs:ro curlimages/curl:8.17.0 -s --cacert /certs/test-ca.pem "$@"; }
