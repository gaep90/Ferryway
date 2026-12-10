# Start a throwaway rclone serve restic --append-only on the test network.
rclone_up() {
  docker rm -f fw-s0-rclone >/dev/null 2>&1 || true
  docker volume rm fw-s0-dest >/dev/null 2>&1 || true
  docker run -d --name fw-s0-rclone --network $NET -v fw-s0-dest:/dest $RCLONE_IMG \
    serve restic --append-only --addr :8080 /dest >/dev/null
  sleep 2
}
rclone_down() { docker rm -f fw-s0-rclone >/dev/null 2>&1 || true; docker volume rm fw-s0-dest >/dev/null 2>&1 || true; }
# Manifest of a volume: type, mode, owner, size, mtime, link target, inode-group, sha256.
manifest() { # manifest <volume>
  docker run --rm -v "$1":/v:ro alpine:3.22 sh -c '
    cd /v && find . -mindepth 1 | sort | while read -r p; do
      if [ -L "$p" ]; then echo "$p L $(stat -c "%a %u:%g" "$p") -> $(readlink "$p")";
      elif [ -d "$p" ]; then echo "$p D $(stat -c "%a %u:%g %Y" "$p")";
      else echo "$p F $(stat -c "%a %u:%g %s %Y %h" "$p") $(sha256sum "$p" | cut -d" " -f1)"; fi
    done'
}
