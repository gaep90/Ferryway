#!/usr/bin/env bash
# K12: helper container reading files of other owners (Q11). Profile of the definition helper:
# --network none, read-only rootfs, no-new-privileges, tmpfs /tmp, read-only bind at the same path,
# CapDrop ALL plus at most one capability. Runs as root (uid 0), as the agent image does.
# Fixture: 0700 directories and 0600/0400/0000 files owned by uids 1234 and 2000 (invented content).
PFX=fw-s4; source "$(dirname "$0")/lib.sh"; FAILED=0; trap cleanup EXIT; cleanup
D=$WORK/fw-s4-k12; fresh fw-s4-k12
docker run --rm --name $PFX-k12-mk -v "$WORK:$WORK" $BB sh -c "
  cd $D && printf 'DB_PASSWORD=test-only-secret\n' > .env && printf 'services: {}\n' > compose.yaml &&
  mkdir sub && printf 'x\n' > sub/f && printf 'y\n' > zero &&
  chown 2000:2000 sub sub/f && chmod 0700 sub && chmod 0400 sub/f &&
  chown 1234:1234 . .env compose.yaml && chmod 0700 . && chmod 0600 .env && chmod 0640 compose.yaml && chmod 0000 zero"
probe() {   # probe <label> <docker run args...>
  local label=$1; shift
  docker run --rm --name $PFX-k12-h --network none --read-only --security-opt no-new-privileges --tmpfs /tmp \
    --mount "type=bind,src=$D,dst=$D,readonly" "$@" $BB sh -c "
    r() { if \"\$@\" >/dev/null 2>&1; then echo -n ok; else echo -n denied; fi; }
    echo \"  $label: \$(grep CapEff /proc/self/status | tr -d '\t') list dir=\$(r ls $D) read .env(1234,0600)=\$(r cat $D/.env)\" \
      \"read sub/f(2000,0700 dir,0400)=\$(r cat $D/sub/f) read zero(root,0000)=\$(r cat $D/zero) write=\$(r touch $D/new)\" \
      \"write tmpfs=\$(r touch /tmp/x)\""
}
out=$(probe "CapDrop ALL" --cap-drop ALL); echo "$out"
echo "$out" | grep -q "list dir=denied read .env(1234,0600)=denied" && pass "CapDrop ALL alone cannot read other owners' files (negative control)" || fail "negative control"
out=$(probe "CapDrop ALL + DAC_READ_SEARCH" --cap-drop ALL --cap-add DAC_READ_SEARCH); echo "$out"
echo "$out" | grep -q "CapEff:0000000000000004 list dir=ok read .env(1234,0600)=ok read sub/f(2000,0700 dir,0400)=ok read zero(root,0000)=ok write=denied" \
  && pass "DAC_READ_SEARCH only: lists and reads every file, cannot write the read-only mount" || fail "DAC_READ_SEARCH"
probe "CapDrop ALL + DAC_OVERRIDE (comparison)" --cap-drop ALL --cap-add DAC_OVERRIDE
probe "Docker default capabilities (comparison)"
exit $FAILED
