#!/usr/bin/env bash
# C3: restic restore --delete brings a volume back identical to the snapshot.
source "$(dirname "$0")/lib.sh"; source "$(dirname "$0")/lib-rclone.sh"
FAILED=0; net_up; rclone_up
V=fw-s0-vol; docker volume rm $V >/dev/null 2>&1 || true; docker volume create $V >/dev/null
docker run --rm -v $V:/v alpine:3.22 sh -c '
  mkdir -p /v/app/sub /v/empty && echo one > /v/app/a.txt && echo two > /v/app/sub/b.txt
  head -c 3000000 /dev/urandom > /v/app/big.bin && chown 1234:5678 /v/app/a.txt && chmod 640 /v/app/a.txt
  ln -s app/a.txt /v/link && ln /v/app/sub/b.txt /v/hard.txt && touch -d "2020-01-02 03:04:05" /v/app/sub/b.txt'
manifest $V > /tmp/fw-s0-before.txt
REPO=rest:http://fw-s0-rclone:8080/vol/
restic_c $REPO init -q
RESTIC_DOCKER_ARGS="-v $V:/data:ro" restic_c $REPO backup -q /data >/dev/null
# Damage: modify, add, delete, chmod, chown, retarget symlink
docker run --rm -v $V:/v alpine:3.22 sh -c '
  echo changed > /v/app/a.txt; echo new > /v/app/extra.txt; mkdir /v/newdir; echo x > /v/newdir/y
  rm /v/app/sub/b.txt; chmod 777 /v/app/big.bin; chown 1:1 /v/app; rm /v/link; ln -s nowhere /v/link
  dd if=/dev/zero of=/v/app/big.bin bs=1 count=10 seek=100 conv=notrunc 2>/dev/null; rmdir /v/empty'
RESTIC_DOCKER_ARGS="-v $V:/data" restic_c $REPO restore latest:/data --target /data --delete -q
manifest $V > /tmp/fw-s0-after.txt
if diff /tmp/fw-s0-before.txt /tmp/fw-s0-after.txt; then pass "volume identical after restore --delete (content, mode, owner, mtime, symlink, hardlink count)"
else fail "differences after restore --delete"; fi
docker volume rm $V >/dev/null; rclone_down; exit $FAILED
