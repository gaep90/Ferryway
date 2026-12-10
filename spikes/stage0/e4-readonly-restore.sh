#!/usr/bin/env bash
# E4: a restore needs only read access when restic runs with --no-lock.
source "$(dirname "$0")/lib.sh"; source "$(dirname "$0")/lib-rclone.sh"; source "$(dirname "$0")/lib-proxy.sh"
FAILED=0; net_up; proxy_up nginx
V=fw-s0-e4; docker volume rm $V >/dev/null 2>&1 || true; docker volume create $V >/dev/null
docker run --rm -v $V:/v alpine:3.22 sh -c 'echo hello > /v/a'
restic_tls node-a stack-a init -q
RESTIC_DOCKER_ARGS="-v $V:/data:ro" restic_tls node-a stack-a backup -q /data >/dev/null
docker run --rm -v fw-s0-authstate:/s busybox:1.37 sh -c 'echo node-a > /s/readonly'
V2=fw-s0-e4b; docker volume rm $V2 >/dev/null 2>&1 || true; docker volume create $V2 >/dev/null
RESTIC_DOCKER_ARGS="-v $V2:/data" restic_tls node-a stack-a restore latest:/data --target /data -q >/dev/null 2>&1 \
  && fail "restore with lock worked in read-only mode" || pass "restore without --no-lock refused (needs to write a lock)"
RESTIC_DOCKER_ARGS="-v $V2:/data" restic_tls node-a stack-a --no-lock restore latest:/data --target /data -q \
  && pass "restore --no-lock works with GET/HEAD only" || fail "restore --no-lock"
docker run --rm -v $V2:/v busybox:1.37 cat /v/a | grep -q hello && pass "data restored" || fail "data"
RESTIC_DOCKER_ARGS="-v $V:/data:ro" restic_tls node-a stack-a backup -q /data >/dev/null 2>&1 \
  && fail "backup allowed in read-only mode" || pass "backup refused in read-only mode"
docker run --rm -v fw-s0-authstate:/s busybox:1.37 sh -c 'cut -d" " -f2 /s/calls | sort | uniq -c' | tr '\n' ' '; echo
docker volume rm $V $V2 >/dev/null; proxy_down; exit $FAILED
