#!/bin/sh
# Stage 9 checks M1-M7 inside restic/restic:0.20.0 (run by run.sh). Repositories live in /w.
# Every value is a throwaway test value.
set -u
export RESTIC_PASSWORD=test-only-spike-password
export TZ=UTC
# As the central: the cache on a writable volume (its root filesystem is read-only).
export RESTIC_CACHE_DIR=/w/cache
# Temporary packs of backup and prune need a writable TMPDIR (the root is read-only here).
mkdir -p /w/tmp; export TMPDIR=/w/tmp
R=/w/repo
say() { printf '\n== %s\n' "$*"; }
snap() { # snap <repo> <content> <time>
  printf '%s' "$2" | restic -r "$1" backup --stdin --stdin-filename data --time "$3" --json --quiet \
    | sed -n 's/.*"snapshot_id":"\([0-9a-f]*\)".*/\1/p'
}

say "M1 forget: a missing id makes restic remove nothing"
restic -r $R init >/dev/null
A=$(snap $R one "2026-01-01 00:00:00"); B=$(snap $R two "2026-01-02 00:00:00")
restic -r $R forget "$(printf 'a%.0s' $(seq 64))" >/dev/null 2>&1; echo "missing id alone: exit $?"
restic -r $R forget "$A" "$(printf 'a%.0s' $(seq 64))" >/dev/null 2>&1; echo "known + missing: exit $?"
echo "snapshots left: $(restic -r $R snapshots --json | grep -o '"id"' | wc -l)"

say "M2 subsets: the 8 groups cover every pack"
for i in $(seq 1 14); do head -c 300000 /dev/urandom | restic -r $R backup --stdin --stdin-filename f$i --quiet >/dev/null; done
total=$(restic -r $R list packs | wc -l); sum=0
for n in 1 2 3 4 5 6 7 8; do
  k=$(restic -r $R check --read-data-subset=$n/8 2>&1 | sed -n 's/^read group #[0-9]* of \([0-9]*\) data packs.*/\1/p')
  sum=$((sum + k)); printf 'group %s: %s packs\n' $n "$k"
done
echo "sum of groups: $sum, list packs: $total"

say "M3 check: exit codes and the JSON summary"
restic -r $R check --json; echo "exit $?"
restic -r /w/none check --json >/dev/null 2>&1; echo "missing repository: exit $?"
RESTIC_PASSWORD=wrong restic -r $R check --json >/dev/null 2>&1; echo "wrong password: exit $?"

say "M4 interrupted prune (SIGKILL), then unlock, prune and check"
restic -r $R forget --keep-last 1 >/dev/null 2>&1  # spike only: the central never passes --keep-*
for d in 0.2 0.5 1; do
  restic -r $R prune --max-unused 0 >/dev/null 2>&1 & p=$!; sleep $d; kill -9 $p 2>/dev/null; wait $p 2>/dev/null
  echo "killed after ${d}s: locks left $(ls $R/locks | wc -l)"
done
restic -r $R prune >/dev/null 2>&1; echo "prune before unlock: exit $?"
restic -r $R unlock --remove-all >/dev/null 2>&1; echo "unlock: exit $?"
restic -r $R prune >/dev/null 2>&1; echo "prune: exit $?"
restic -r $R check --read-data >/dev/null 2>&1; echo "check --read-data: exit $?"

say "M7 damaged index file and damaged snapshot file"
for kind in index snapshots; do
  rm -rf /w/m7; restic -r /w/m7 init >/dev/null
  snap /w/m7 alpha "2026-01-01 00:00:00" >/dev/null; snap /w/m7 beta "2026-01-02 00:00:00" >/dev/null
  f=$(find /w/m7/$kind -type f | head -1); chmod u+w "$f"
  printf '\377' | dd of="$f" bs=1 seek=40 conv=notrunc 2>/dev/null
  out=$(restic -r /w/m7 check --json 2>/w/err); code=$?
  case "$out" in *'"message_type":"summary"'*) s=yes ;; *) s=no ;; esac
  echo "damaged $kind: exit $code, summary line: $s"
done

say "M6 check under a read-only root: the cache on the volume, TMPDIR read-only"
TMPDIR=/tmp restic -r $R check --json >/dev/null 2>/w/err6; echo "check, TMPDIR=/tmp read-only: exit $? $(grep -o 'read-only file system' /w/err6 | head -1)"
TMPDIR=/tmp restic -r $R check --read-data-subset=1/8 --json >/dev/null 2>/w/err6; echo "check with a data subset, TMPDIR=/tmp read-only: exit $? $(grep -o 'read-only file system' /w/err6 | head -1)"
restic -r $R check --read-data-subset=1/8 --json >/dev/null 2>&1; echo "same with TMPDIR on the volume: exit $?"

say "M5 durations, 1 GiB of random data on a local disk"
rm -rf /w/m5; restic -r /w/m5 init >/dev/null
mkdir -p /w/data; head -c 1073741824 /dev/urandom > /w/data/big
s=$(date +%s); restic -r /w/m5 backup /w/data --quiet >/dev/null; echo "backup: $(( $(date +%s) - s )) s"
restic -r /w/m5 forget --keep-last 1 >/dev/null 2>&1
head -c 1048576 /dev/urandom >> /w/data/big; restic -r /w/m5 backup /w/data --quiet >/dev/null
restic -r /w/m5 forget "$(restic -r /w/m5 snapshots --json | sed -n 's/.*"id":"\([0-9a-f]*\)".*/\1/p' | head -1)" >/dev/null 2>&1
rm -f /w/data/big
s=$(date +%s); restic -r /w/m5 prune >/dev/null 2>&1; echo "prune: $(( $(date +%s) - s )) s"
s=$(date +%s); restic -r /w/m5 check --read-data-subset=1/8 >/dev/null 2>&1; echo "check 1/8: $(( $(date +%s) - s )) s"
s=$(date +%s); restic -r /w/m5 check --read-data >/dev/null 2>&1; echo "check all data: $(( $(date +%s) - s )) s"
