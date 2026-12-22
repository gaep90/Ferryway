#!/bin/sh
# Every check on both supported lines, one after the other; logs in out/ (secrets masked).
cd "$(dirname "$0")" || exit 1
export PYTHONDONTWRITEBYTECODE=1
mkdir -p out
for pair in "2.45.5 2.39.9" "2.39.9 2.45.5"; do
  set -- $pair
  for part in ${PARTS:-migrate sequences backup reads rapid}; do
    if [ "$part" = backup ]; then args="$1 $2"; else args="$1"; fi
    # shellcheck disable=SC2086
    python3 "$part.py" $args > "out/$part-$1.log" 2>&1
    echo "$part $1: exit $?, $(tail -1 "out/$part-$1.log")"
  done
done
