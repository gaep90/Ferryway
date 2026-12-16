#!/usr/bin/env bash
# M3 - restart policy "no" on stopped source containers across a node reboot (the dind container
# is restarted: its dockerd starts again on the same data), on Engine 28 and 29.
source "$(dirname "$0")/lib.sh"; FAILED=0
ensure_nodes
for N in $A $B; do
  echo "== $N ($(dx $N version --format '{{.Server.Version}}'))"
  dx $N rm -f r-always r-unless r-onf137 r-onf0 r-no r-setno r-setno-onf r-running >/dev/null 2>&1 || true
  run() { dx $N run -d --name "$1" --restart "$2" $BB "${@:3}" >/dev/null; }
  run r-always always sleep 1d
  run r-unless unless-stopped sleep 1d
  run r-onf137 on-failure:3 sleep 1d                                     # ignores SIGTERM: killed, exit 137
  run r-onf0 on-failure:3 sh -c 'trap "exit 0" TERM; sleep 1d & wait'   # exits 0 on SIGTERM
  run r-no no sleep 1d
  run r-setno always sleep 1d
  run r-setno-onf on-failure:3 sleep 1d
  run r-running always sleep 1d
  sleep 11   # the docs: a policy takes effect after the container ran 10 s
  dx $N stop -t 2 r-always r-unless r-onf137 r-onf0 r-no r-setno r-setno-onf >/dev/null
  dx $N update --restart no r-setno r-setno-onf >/dev/null    # POST /containers/{id}/update on stopped containers
  for c in r-onf137 r-onf0; do note "$c exit code $(dx $N inspect $c --format '{{.State.ExitCode}}')"; done
  restart_node $N; sleep 5
  st() { dx $N inspect "$1" --format '{{.State.Status}}'; }
  for c in r-always r-unless r-onf137 r-onf0 r-no r-setno r-setno-onf r-running; do note "after node restart: $c $(dx $N inspect $c --format '{{.HostConfig.RestartPolicy.Name}} {{.State.Status}}')"; done
  [ "$(st r-always)" = running ] && pass "$N: stopped 'always' container comes back after a node restart" || fail "$N: always"
  [ "$(st r-onf137)" = running ] && pass "$N: stopped 'on-failure' container with a non-zero exit (docker stop timeout, 137) comes back too" || fail "$N: on-failure 137"
  [ "$(st r-onf0)" = exited ] && pass "$N: 'on-failure' with exit 0 stays stopped" || fail "$N: on-failure 0"
  [ "$(st r-unless)" = exited ] && pass "$N: 'unless-stopped' stays stopped" || fail "$N: unless-stopped"
  [ "$(st r-setno)" = exited ] && [ "$(st r-setno-onf)" = exited ] && pass "$N: policy set to 'no' after the stop: both stay stopped" || fail "$N: set-no"
  [ "$(st r-running)" = running ] && pass "$N: running 'always' container restarted with the node (control)" || fail "$N: control"
  dx $N update --restart always r-setno >/dev/null; dx $N update --restart on-failure:3 r-setno-onf >/dev/null
  [ "$(dx $N inspect r-setno --format '{{.HostConfig.RestartPolicy.Name}} {{.State.Status}}')" = "always exited" ] \
    && pass "$N: putting the policy back on a stopped container does not start it" || fail "$N: restore policy"
  [ "$(dx $N inspect r-setno-onf --format '{{.HostConfig.RestartPolicy.MaximumRetryCount}}')" = 3 ] && pass "$N: on-failure retry count put back" || fail "$N: retry count"
  dx $N rm -f r-always r-unless r-onf137 r-onf0 r-no r-setno r-setno-onf r-running >/dev/null
done
exit $FAILED
