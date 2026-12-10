#!/usr/bin/env bash
# C6: Compose adopts a volume created beforehand with its labels (no warning, data kept).
source "$(dirname "$0")/lib.sh"; FAILED=0
D=$(cd "$(dirname "$0")" && pwd)/compose/c6
COMPOSE="docker compose"; $COMPOSE version
try() { # try <project> <label-args...>
  local p=$1; shift
  $COMPOSE -p $p -f $D/compose.yaml down -v >/dev/null 2>&1 || true
  docker volume create "$@" ${p}_data >/dev/null
  docker run --rm -v ${p}_data:/v busybox:1.37 sh -c 'echo restored-marker > /v/marker'
  OUT=$($COMPOSE -p $p -f $D/compose.yaml up -d 2>&1); sleep 2
  echo "$OUT" | grep -i warn || true
  docker logs ${p}-app-1 2>&1 | grep -q restored-marker && echo "data kept" || echo "data lost"
  echo "$OUT" | grep -qi 'already exists but was not created' && WARN=1 || WARN=0
  $COMPOSE -p $p -f $D/compose.yaml down >/dev/null 2>&1
  docker volume inspect ${p}_data >/dev/null 2>&1 && KEPT=1 || KEPT=0
  docker volume rm ${p}_data >/dev/null 2>&1 || true
}
try fwc6a --label com.docker.compose.project=fwc6a --label com.docker.compose.volume=data
[ $WARN = 0 ] && pass "labelled volume adopted without warning" || fail "warning with labels"
try fwc6b
[ $WARN = 1 ] && pass "unlabelled volume gives the 'not created by Docker Compose' warning (control)" || echo "INFO: no warning without labels"
exit $FAILED
