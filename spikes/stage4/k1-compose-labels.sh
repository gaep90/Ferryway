#!/usr/bin/env bash
# K1: Compose labels on containers, for the ways a project can be started.
source "$(dirname "$0")/lib.sh"; FAILED=0; trap cleanup EXIT; cleanup
dc "$HERE" version
B=$WORK/fwprep-k1-base; fresh fwprep-k1-base k1
echo "== 1. single file, no -p (project name from directory), depends_on forms"
dc $B up -d 2>&1 | tail -1
for s in init db app worker; do echo "  [$s]"; labels fwprep-k1-base-$s-1; done
[ "$(label fwprep-k1-base-app-1 com.docker.compose.project)" = fwprep-k1-base ] && pass "project = directory name" || fail project
[ "$(label fwprep-k1-base-app-1 com.docker.compose.project.working_dir)" = "$B" ] && pass "working_dir = absolute dir of compose file" || fail working_dir
DEP=$(label fwprep-k1-base-app-1 com.docker.compose.depends_on | tr , '\n' | sort | paste -sd,)
[ "$DEP" = "db:service_healthy:true,init:service_completed_successfully:false" ] \
  && pass "depends_on = 'service:condition:restart' joined by commas (order not stable)" || fail "depends_on format ($DEP)"
[ "$(label fwprep-k1-base-worker-1 com.docker.compose.depends_on | grep -c required || true)" = 0 ] && pass "depends_on: 'required' not recorded" || fail required
[ -z "$(label fwprep-k1-base-app-1 com.docker.compose.project.environment_file)" ] \
  && pass "default .env: no environment_file label" || fail "environment_file label present for default .env"
echo "== 2. scale: container-number"
dc $B up -d --scale worker=2 2>&1 | tail -1
for n in 1 2; do echo "  worker-$n container-number=$(label fwprep-k1-base-worker-$n com.docker.compose.container-number)"; done
echo "== 3. compose run -d (one-off container)"
dc $B run -d --name fwprep-k1-oneoff app sleep 60 >/dev/null 2>&1
labels fwprep-k1-oneoff
[ "$(label fwprep-k1-oneoff com.docker.compose.oneoff)" = True ] && pass "run: oneoff=True" || fail oneoff
[ "$(label fwprep-k1-base-app-1 com.docker.compose.oneoff)" = False ] && pass "up: oneoff=False" || fail oneoff-up
[ -z "$(label fwprep-k1-oneoff com.docker.compose.container-number)" ] && pass "run: no container-number, has slug" || fail slug
echo "== 4. -p and two -f files, relative paths"
dc $B -p fwprep-k1-multi -f compose.yaml -f extra.yaml up -d app 2>&1 | tail -1
echo "  project=$(label fwprep-k1-multi-app-1 com.docker.compose.project)"
echo "  config_files=$(label fwprep-k1-multi-app-1 com.docker.compose.project.config_files | mask)"
echo "== 5. two -f files, absolute paths, compose CLI started from another directory"
dc $WORK -p fwprep-k1-abs -f $B/compose.yaml -f $B/extra.yaml up -d app 2>&1 | tail -1
echo "  config_files=$(label fwprep-k1-abs-app-1 com.docker.compose.project.config_files | mask)"
echo "  working_dir=$(label fwprep-k1-abs-app-1 com.docker.compose.project.working_dir | mask)"
echo "== 6. override file auto-loaded"
O=$WORK/fwprep-k1-ovr; fresh fwprep-k1-ovr k1; mv $O/compose.override.yaml.off $O/compose.override.yaml
dc $O up -d worker 2>&1 | tail -1
echo "  config_files=$(label fwprep-k1-ovr-worker-1 com.docker.compose.project.config_files | mask)"
echo "== 7. --env-file"
dc $B -p fwprep-k1-envf --env-file custom.env up -d app 2>&1 | tail -1
EF=$(label fwprep-k1-envf-app-1 com.docker.compose.project.environment_file)
echo "  environment_file=$(echo $EF | mask)"
[ "$EF" = "$B/custom.env" ] && pass "--env-file: absolute path in environment_file label" || fail "--env-file label"
docker exec fwprep-k1-envf-app-1 env | grep GREETING | sed 's/^/  /'
echo "  [no .env file at all]"
N=$WORK/fwprep-k1-noenv; fresh fwprep-k1-noenv k1; rm $N/.env
dc $N up -d app 2>&1 | tail -1
echo "  environment_file='$(label fwprep-k1-noenv-app-1 com.docker.compose.project.environment_file)'"
echo "== 8. --project-directory different from the compose file directory"
F=$WORK/fwprep-k1-files; fresh fwprep-k1-files k1; rm $F/.env $F/app.env
D=$WORK/fwprep-k1-pdir; fresh fwprep-k1-pdir; cp $HERE/compose/k1/.env $HERE/compose/k1/app.env $D/
dc $WORK --project-directory $D -f $F/compose.yaml up -d app 2>&1 | tail -1
labels fwprep-k1-pdir-app-1
docker exec fwprep-k1-pdir-app-1 env | grep -E 'GREETING|APP_MODE' | sed 's/^/  /'
echo "== 9. plain docker run"
docker run -d --name fwprep-k1-plain $BB sleep 60 >/dev/null
echo "  labels=$(docker inspect fwprep-k1-plain --format '{{json .Config.Labels}}')"
docker run -d --name fwprep-k1-plainl --label io.example.k=v $BB sleep 60 >/dev/null
echo "  with --label: $(docker inspect fwprep-k1-plainl --format '{{json .Config.Labels}}')"
[ "$(label fwprep-k1-plain com.docker.compose.project)" = "" ] && pass "docker run: no compose labels" || fail plain
echo "== 10. same as case 1 with the host's Compose, if installed (version differs from the image)"
if docker compose version >/dev/null 2>&1; then
  docker compose version
  (cd $B && docker compose -p fwprep-k1-host up -d app 2>&1 | tail -1); labels fwprep-k1-host-app-1
  docker compose -p fwprep-k1-host down -v >/dev/null 2>&1 || true
else note "no host Compose"; fi
for p in fwprep-k1-base fwprep-k1-multi fwprep-k1-abs fwprep-k1-ovr fwprep-k1-envf fwprep-k1-noenv fwprep-k1-pdir; do
  dc $WORK -p $p down -v --remove-orphans >/dev/null 2>&1 || true; done
exit $FAILED
