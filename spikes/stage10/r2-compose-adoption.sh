#!/usr/bin/env bash
# R2: Compose 5.8.0 (standalone binary, as in the agent image) with a project network and a
# project volume created beforehand through the Engine API with the Compose labels; plus
# "up --no-build" with a build-only service whose image is missing. Objects: wa10-r2-*.
set -euo pipefail

P=wa10-r2; DIR=$(cd "$(dirname "$0")" && pwd)/.work-r2; mkdir -p "$DIR"; FAILED=0
pass() { echo "PASS: $*"; }; fail() { echo "FAIL: $*"; FAILED=1; }
compose() { docker run --rm -v /var/run/docker.sock:/var/run/docker.sock -v "$DIR:$DIR" \
  --entrypoint /docker-compose docker/compose-bin:v5.8.0 -p $P --project-directory "$DIR" -f "$DIR/compose.yaml" "$@"; }
cleanup() { compose down -v -t 1 >/dev/null 2>&1 || true; docker rm -f $(docker ps -aq --filter label=com.docker.compose.project=$P) >/dev/null 2>&1 || true
  docker volume rm -f ${P}_data >/dev/null 2>&1 || true; docker network rm ${P}_back >/dev/null 2>&1 || true; rm -rf "$DIR"; }
trap cleanup EXIT
cat > "$DIR/compose.yaml" <<'Y'
services:
  app:
    image: busybox:1.37
    command: ["sleep", "3600"]
    volumes: [data:/data]
    networks: [back]
volumes:
  data: {}
networks:
  back:
    ipam:
      config: [{subnet: 198.51.100.0/24}]
Y
docker volume create --label com.docker.compose.project=$P --label com.docker.compose.volume=data ${P}_data >/dev/null
docker network create --subnet 198.51.100.0/24 --label com.docker.compose.project=$P \
  --label com.docker.compose.network=back ${P}_back >/dev/null
out=$(compose up -d 2>&1) && rc=0 || rc=$?
echo "$out" | tail -n 5
[ $rc = 0 ] && pass "up with pre-created labelled volume and network" || fail "up exit $rc"
echo "$out" | grep -qi "not created by" && fail "Compose warned about a pre-created object" || pass "no adoption warning"
[ "$(docker network ls -q --filter name=^${P}_back$ | wc -l)" = 1 ] && pass "one network ${P}_back" || fail "network count"
cat > "$DIR/compose.yaml" <<'Y'
services:
  built:
    build: .
    image: wa10-r2-built:never
Y
echo 'FROM busybox:1.37' > "$DIR/Dockerfile"
out=$(compose up -d --no-build 2>&1) && rc=0 || rc=$?
echo "no-build exit=$rc: $(echo "$out" | tail -n 2 | tr '\n' ' ' | cut -c1-300)"
[ $rc != 0 ] && pass "up --no-build fails when a build-only image is missing" || fail "up --no-build succeeded"
[ -z "$(docker images -q wa10-r2-built:never)" ] && pass "nothing built" || fail "image built"
exit $FAILED
