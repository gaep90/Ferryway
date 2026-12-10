#!/usr/bin/env bash
# R1: restic 0.20.0 restore of one volume from a "<id>:/data/volumes/<name>" subfolder into
# another volume, with the restore service-container profile: read-only rootfs, tmpfs /tmp,
# no-new-privileges, CapDrop ALL plus only the capabilities listed in CAPS, --no-lock --no-cache,
# repository mounted read-only. Checks: content, mode, owner, mtime, symlinks, hard links,
# --delete of extra files, the target root (restic leaves it alone: it is fixed afterwards from
# the root node of "restic ls --json", as the agent's helper does), the JSON output with and
# without --quiet, a missing subfolder, and dump. Every Docker object is named wa10-r1-*;
# all values are invented.
set -euo pipefail
IMG=restic/restic:0.20.0
PW=test-only-password
SRC=wa10-r1-src; DST=wa10-r1-dst; REPO=wa10-r1-repo
CAPS=${CAPS:-"--cap-add CHOWN --cap-add DAC_OVERRIDE --cap-add FOWNER --cap-add FSETID --cap-add MKNOD"}
FAILED=0
pass() { echo "PASS: $*"; }
fail() { echo "FAIL: $*"; FAILED=1; }
cleanup() { docker volume rm -f $SRC $DST $REPO >/dev/null 2>&1 || true; }
trap cleanup EXIT
cleanup
for v in $SRC $DST $REPO; do docker volume create $v >/dev/null; done
manifest() { # manifest <volume>: type, mode, owner, size, mtime, link target, link count, sha256
  docker run --rm -v "$1":/v:ro alpine:3.22 sh -c 'cd /v && find . | sort | while read -r f; do
    s=$(stat -c "%F %a %u:%g %s %Y %h" "$f"); t=""; [ -L "$f" ] && t=$(readlink "$f")
    h=""; [ -f "$f" ] && [ ! -L "$f" ] && h=$(sha256sum "$f" | cut -c1-16); echo "$f|$s|$t|$h"; done'
}
docker run --rm -v $SRC:/v alpine:3.22 sh -c '
  chown 70:70 /v && chmod 750 /v
  mkdir -p /v/app/sub /v/owneronly && echo one > /v/app/a.txt && echo two > /v/app/sub/b.txt
  head -c 300000 /dev/urandom > /v/app/big.bin && chown 1234:5678 /v/app/a.txt && chmod 640 /v/app/a.txt
  chown 2000:2000 /v/owneronly && chmod 700 /v/owneronly && echo s > /v/owneronly/secret && chmod 400 /v/owneronly/secret
  chown 2000:2000 /v/owneronly/secret && echo r > /v/root0000 && chmod 0000 /v/root0000
  echo g > /v/app/setgid && chown 1234:4321 /v/app/setgid && chmod 2755 /v/app/setgid
  ln -s app/a.txt /v/link && ln /v/app/sub/b.txt /v/hard.txt && touch -d "2020-01-02 03:04:05" /v/app/sub/b.txt
  mkfifo /v/fifo'
manifest $SRC > /tmp/wa10-r1-src.txt
docker run --rm -e RESTIC_PASSWORD=$PW -v $REPO:/repo $IMG -r /repo init -q
docker run --rm -e RESTIC_PASSWORD=$PW -v $REPO:/repo -v $SRC:/data/volumes/$SRC:ro --cap-add DAC_READ_SEARCH $IMG \
  -r /repo backup -q --host node-example /data >/dev/null
SNAP=$(docker run --rm -e RESTIC_PASSWORD=$PW -v $REPO:/repo $IMG -r /repo snapshots --json --latest 1 | sed 's/.*"id":"\([0-9a-f]*\)".*/\1/')
# Pre-existing different content in the target.
docker run --rm -v $DST:/v alpine:3.22 sh -c 'echo old > /v/extra.txt; mkdir /v/olddir; echo x > /v/olddir/y; chmod 777 /v'
profile="--read-only --tmpfs /tmp:rw,nosuid,nodev,size=16m --security-opt no-new-privileges --cap-drop ALL $CAPS --network none"
run_restore() { # run_restore <subfolder> <extra restic args...>
  local sub=$1; shift
  docker run --rm $profile -e RESTIC_PASSWORD=$PW -v $REPO:/repo:ro -v $DST:/restore/target $IMG \
    -r /repo --no-lock --no-cache --json restore "$SNAP:$sub" --target /restore/target "$@"
}
set +e
out=$(run_restore /data/volumes/$SRC --delete 2>/tmp/wa10-r1-err.txt); rc=$?
set -e
echo "exit=$rc"; echo "--- stdout (last 2 lines)"; echo "$out" | tail -n 2; echo "--- stderr"; head -c 2000 /tmp/wa10-r1-err.txt; echo
[ $rc = 0 ] && pass "restore exit 0 with the restricted profile" || fail "restore exit $rc"
manifest $DST > /tmp/wa10-r1-dst.txt
if diff <(tail -n +2 /tmp/wa10-r1-src.txt) <(tail -n +2 /tmp/wa10-r1-dst.txt); then pass "target identical below the root"; else fail "differences below the root"; fi
[ "$(head -n 1 /tmp/wa10-r1-src.txt)" != "$(head -n 1 /tmp/wa10-r1-dst.txt)" ] && echo "NOTE: restic left the target root as it was: $(head -n 1 /tmp/wa10-r1-dst.txt)"
# Root fix: the first node of "ls --json <snap> <dir>" is the directory itself.
node=$(docker run --rm -e RESTIC_PASSWORD=$PW -v $REPO:/repo:ro $IMG -r /repo --no-lock --no-cache ls --json "$SNAP" /data/volumes/$SRC \
  | grep "\"path\":\"/data/volumes/$SRC\"" | head -n 1)
num() { echo "$node" | sed "s/.*\"$1\":\([0-9]*\).*/\1/"; }
uid=$(num uid); gid=$(num gid); mode=$(num mode)
mtime=$(echo "$node" | sed 's/.*"mtime":"\([^".]*\)[^"]*".*/\1/' | tr T ' ')
perm=$(( mode % 512 + ( (mode >> 23) & 1 ) * 2048 + ( (mode >> 22) & 1 ) * 1024 + ( (mode >> 20) & 1 ) * 512 ))
docker run --rm --read-only --security-opt no-new-privileges --cap-drop ALL $CAPS --network none -v $DST:/t alpine:3.22 \
  sh -c "chown $uid:$gid /t && chmod $(printf %o $perm) /t && touch -d '$mtime' /t"
manifest $DST > /tmp/wa10-r1-dst.txt
if diff /tmp/wa10-r1-src.txt /tmp/wa10-r1-dst.txt; then pass "target identical to the source after the root fix"; else fail "differences after the root fix"; fi
echo "$out" | grep -q '"message_type":"summary"' && pass "JSON summary line present" || fail "no JSON summary"
set +e
q=$(run_restore /data/volumes/$SRC --delete --quiet 2>/dev/null); qrc=$?
echo "--- --quiet stdout"; echo "$q" | head -c 600; echo; echo "quiet exit=$qrc"
m=$(run_restore /data/volumes/wa10-r1-missing --delete 2>&1); mrc=$?
echo "--- missing subfolder: exit=$mrc"; echo "$m" | tail -n 3 | head -c 800; echo
d=$(docker run --rm $profile -e RESTIC_PASSWORD=$PW -v $REPO:/repo:ro $IMG -r /repo --no-lock --no-cache dump "$SNAP" /data/volumes/$SRC/app/a.txt 2>&1); drc=$?
set -e
echo "--- dump: exit=$drc content=$d"
[ "$d" = one ] && pass "dump prints the file content" || fail "dump"
exit $FAILED
