#!/usr/bin/env bash
# K2: is the Compose definition on disk still the one the containers run?
# Compares two signals after each change: file mtime vs container Created, and the
# com.docker.compose.config-hash label vs `docker compose config --hash` on the current files.
# Hash runners: the pinned CLI image, optionally HASH_IMG2 (another docker:*-cli image already
# present locally), and the host Compose if installed.
source "$(dirname "$0")/lib.sh"; FAILED=0; trap cleanup EXIT; cleanup
P=fwprep-k2; D=$WORK/$P; fresh $P k2
runners=(img); [ -n "${HASH_IMG2:-}" ] && runners+=(img2); docker compose version >/dev/null 2>&1 && runners+=(host)
hash_of() { # hash_of <runner> <dir> <service>
  case $1 in
    img)  dc "$2" -p $P config --hash "$3" ;;
    img2) docker run --rm --name "$PFX-cli2-$$" -v /var/run/docker.sock:/var/run/docker.sock -v "$WORK:$WORK" -w "$2" "$HASH_IMG2" docker compose -p $P config --hash "$3" ;;
    host) (cd "$2" && docker compose -p $P config --hash "$3") ;;
  esac 2>/dev/null | awk '{print $2}'
}
ver_of() { case $1 in img) dc "$WORK" version --short;; img2) docker run --rm --name "$PFX-cli2-$$" "$HASH_IMG2" docker compose version --short;; host) docker compose version --short;; esac; }
for r in "${runners[@]}"; do echo "hash runner $r = Compose $(ver_of $r)"; done
dc $D up -d 2>&1 | tail -1
ts() { date -d "$1" +%s.%N; }
state() { # state <dir> <label>
  local dir=$1; echo "-- $2"
  local newest=0 f m; for f in compose.yaml .env app.env; do m=$(stat -c %Y.%y "$dir/$f" 2>/dev/null | cut -d. -f1); [ "${m:-0}" -gt "$newest" ] && newest=$m; done
  for s in app web; do
    local c=$P-$s-1 lab cr line; lab=$(label $c com.docker.compose.config-hash); cr=$(docker inspect $c --format '{{.Created}}')
    line="   $s: files newer than container=$([ "$newest" -gt "$(ts "$cr" | cut -d. -f1)" ] && echo yes || echo no)"
    for r in "${runners[@]}"; do line+="  $r-hash=$([ "$(hash_of $r "$dir" $s)" = "$lab" ] && echo same || echo DIFF)"; done
    echo "$line"
  done
}
sleep 1.1; state $D "a. just deployed"
sleep 1.1; touch $D/compose.yaml; state $D "b. touch compose.yaml (no change)"
echo "# a comment" >> $D/compose.yaml; state $D "c. comment added"
sed -i 's/hello-from-dotenv/changed-in-dotenv/' $D/.env; state $D "d. .env value changed (interpolated into app)"
sed -i 's/hello-from-dotenv/changed-in-dotenv/;s/changed-in-dotenv/hello-from-dotenv/' $D/.env
printf 'GREETING=hello-from-dotenv\n' > $D/.env; printf 'APP_MODE=changed\n' > $D/app.env
state $D "e. .env reverted, service env_file (app.env) changed"
printf 'APP_MODE=example\n' > $D/app.env; sed -i 's/"sleep", "3600"]$/"sleep", "3601"]/' $D/compose.yaml
sed -i '0,/"3601"/s//"3600"/' $D/compose.yaml   # app back to 3600, web keeps 3601
state $D "f. app.env reverted, web command changed"
before=$(docker inspect $P-app-1 $P-web-1 --format '{{.Name}} {{.Created}}')
dc $D up -d 2>&1 | grep -E 'Recreate|Running' | sed 's/^/   /'
after=$(docker inspect $P-app-1 $P-web-1 --format '{{.Name}} {{.Created}}')
diff <(echo "$before") <(echo "$after") | grep '^>' | sed 's/^/   recreated: /' || true
sleep 1.1; state $D "g. after up -d"
echo "== h. project directory moved"
M=$WORK/$P-moved; mv $D $M
CF=$(label $P-app-1 com.docker.compose.project.config_files)
[ -e "$CF" ] && fail "label path still exists" || pass "config_files label points to a missing file -> 'definition moved'"
echo "   working_dir label=$(label $P-app-1 com.docker.compose.project.working_dir | mask)"
state $M "h1. hashes computed from the new location (same -p)"
dc $M -p $P up -d 2>&1 | grep -E 'Recreate|Running' | sed 's/^/   /'
echo "   after up -d from new dir: web working_dir=$(label $P-web-1 com.docker.compose.project.working_dir | mask) app working_dir=$(label $P-app-1 com.docker.compose.project.working_dir | mask)"
dc $WORK -p $P down -v >/dev/null 2>&1 || true
exit $FAILED
