#!/usr/bin/env bash
# Shared helpers for stage 0 checks. All names and values are invented.
set -euo pipefail
NET=fw-s0
RESTIC_IMG=restic/restic:0.20.0
RCLONE_IMG=rclone/rclone:1.76.1
# Throwaway test password, never a real secret.
TEST_PW=test-only-password
pass() { echo "PASS: $*"; }
fail() { echo "FAIL: $*"; FAILED=1; }
net_up() { docker network inspect $NET >/dev/null 2>&1 || docker network create $NET >/dev/null; }
restic_c() { # restic_c <repo-url> <args...> ; extra docker args via RESTIC_DOCKER_ARGS
  local repo=$1; shift
  docker run --rm --network $NET ${RESTIC_DOCKER_ARGS:-} -e RESTIC_PASSWORD=$TEST_PW -e RESTIC_REPOSITORY="$repo" $RESTIC_IMG "$@"
}
