#!/usr/bin/env bash
# C8: the agent recreates a Compose stack from saved files, running the compose CLI plugin
# inside a container (docker:29.1-cli) with the Docker socket. The working dir is mounted at
# the same absolute path as on the host, so relative binds resolve to host paths.
source "$(dirname "$0")/lib.sh"; FAILED=0
SRC=$(cd "$(dirname "$0")" && pwd)/compose/c8-src
WD=$(cd "$(dirname "$0")" && pwd)/compose/c8-work; P=fwc8
rm -rf $WD; cp -a $SRC $WD
docker compose -p $P --project-directory $WD up -d >/dev/null 2>&1   # original deployment
CF=$(docker inspect $P-web-1 --format '{{index .Config.Labels "com.docker.compose.project.config_files"}}')
WDL=$(docker inspect $P-web-1 --format '{{index .Config.Labels "com.docker.compose.project.working_dir"}}')
echo "labels: working_dir=$WDL config_files=$CF"
docker compose -p $P --project-directory $WD down >/dev/null 2>&1      # stack gone, volume kept
rm -rf $WD; mkdir -p $WD; cp -a $SRC/. $WD/                            # files put back from the copy
AGENT="docker run --rm -v /var/run/docker.sock:/var/run/docker.sock -v $WD:$WD:ro -w $WD docker:29.1-cli"
$AGENT docker compose version
$AGENT docker compose -p $P --project-directory $WD up -d 2>&1 | tail -2; sleep 2
L=$(docker logs $P-web-1 2>&1)
echo "$L" | grep -q greeting=hello-from-env && pass ".env applied" || fail ".env ($L)"
echo "$L" | grep -q setting=example && pass "relative bind resolved to host path" || fail "bind ($L)"
CF2=$(docker inspect $P-web-1 --format '{{index .Config.Labels "com.docker.compose.project.config_files"}}')
[ "$CF2" = "$CF" ] && pass "labels identical to original deployment" || fail "labels differ ($CF2)"
docker compose -p $P --project-directory $WD down -v >/dev/null 2>&1; rm -rf $WD; exit $FAILED
