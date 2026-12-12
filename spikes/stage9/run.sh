#!/usr/bin/env bash
# Runs checks.sh in restic/restic:0.20.0 with a read-only root (the central's container has one)
# and a throwaway volume. Every Docker object is named wb9-s9-* and removed at the end.
set -euo pipefail
cd "$(dirname "$0")"
mkdir -p out
trap 'docker rm -f wb9-s9-run >/dev/null 2>&1 || true; docker volume rm -f wb9-s9-work >/dev/null 2>&1 || true' EXIT
docker volume create wb9-s9-work >/dev/null
docker run --rm --name wb9-s9-run --read-only -v wb9-s9-work:/w -v "$PWD/checks.sh:/checks.sh:ro" \
  --entrypoint sh restic/restic:0.20.0 /checks.sh 2>&1 | tee out/checks.log
