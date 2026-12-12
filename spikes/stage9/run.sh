#!/usr/bin/env bash
# Runs checks.sh in restic/restic:0.20.0 with a read-only root (the central's container has one)
# and a throwaway volume. Every Docker object is named $FW_TEST_NAME_PREFIX-s9-* (default
# fw-test) and removed at the end.
set -euo pipefail
cd "$(dirname "$0")"
mkdir -p out
P="${FW_TEST_NAME_PREFIX:-fw-test}-s9"
trap 'docker rm -f "$P-run" >/dev/null 2>&1 || true; docker volume rm -f "$P-work" >/dev/null 2>&1 || true' EXIT
docker volume create "$P-work" >/dev/null
docker run --rm --name "$P-run" --read-only -v "$P-work:/w" -v "$PWD/checks.sh:/checks.sh:ro" \
  --entrypoint sh restic/restic:0.20.0 /checks.sh 2>&1 | tee out/checks.log
