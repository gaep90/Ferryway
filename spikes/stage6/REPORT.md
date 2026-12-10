# Stage 6 – external behaviour checks (backup mechanics)

Date: 2026-12-10. Host: Docker Engine 29.10.0 (API 1.57), x86_64, LXC.
Rerun: `./run-all.sh` (needs Docker and the pinned images below; B5 builds `journal/` with the Go image of `./dev`). Logs, with host paths masked, go to `out/`.
All names and values are invented test data. Every Docker object is named `fwprep5-s6-*`, and only those are removed. No image is built, no host port is published, and the Docker daemon is never restarted.
Each claim is marked **tested** (with its script), **docs** or **source** (with a link), or **proposed**. Timings are from the final run; earlier runs differ by up to about 1 s.

## Versions tested

| Tool | Version | How |
| --- | --- | --- |
| Docker Engine | 29.10.0, API 1.57 | host daemon; the B5 spike calls API 1.48 (Engine 28 maximum) |
| Compose | 5.0.1 | `docker:29.1-cli`, as in stage 4 |
| restic | 0.20.0 | `restic/restic:0.20.0` as the service-container stand-in: read-only root, password on stdin, `exec restic` (stage 0 E1) |
| rclone | 1.76.1 | `serve restic --append-only` for the node, plus a full-access `serve restic` on the same volume for the central |
| Go | 1.27.5 | `golang:1.27-alpine` through the `go_` helper of `./dev`, sourced by `dev_go` in `lib.sh` (`./dev` has no command for modules outside `agent/` and `tools/recover/`; `./dev` is unchanged) |
| Test containers | busybox 1.37, python 3.13-alpine | |

## Results

| # | Check | Script | Result |
| --- | --- | --- | --- |
| B1 | Stop/start order from labels, StartedAt, stop timeout, `network_mode: service:x` | `b1-stop-start-order.sh`, `order.py` | PASS. Compose records `service:x` as a `depends_on` entry. A sidecar left running keeps a dead network namespace |
| B2 | Health wait, crash loops, restart policies after a manual stop, health events | `b2-health-wait.sh` | PASS. `State.Running` is true while Docker restarts a container |
| B3 | restic in a service container: mounts, capabilities, host/tags/parent, JSON, exit codes, cancel, lost repository | `b3-restic-service-container.sh` | PASS. See the capability, signal and lost-repository findings below |
| B4 | Data snapshot (node) and metadata snapshot (central) linked by tag | `b4-single-logical-copy.sh` | PASS. restic's own counts differ from a per-path count; the manifest computes its own |
| B5 | Journal: atomic write, recovery after `docker kill` and a simulated reboot, at most once | `b5-journal-recovery.sh`, `journal/main.go` | PASS. Durability after power loss is docs only |
| B6 | Downtime limit: interrupt at the deadline, restart, real downtime | `b6-downtime-limit.sh` | PASS. Real downtime = limit + interrupt + start and health wait |

## B1 – stop/start order (tested)

- **Labels** (Compose 5.0.1):
  - `depends_on` is `service:condition:restart`, comma-joined (stage 4 K1).
  - `network_mode: "service:app"` is stored as `NetworkMode=container:<app id>` **and** as `app:service_started:true` in `depends_on`.
  - `stop_grace_period: 3s` becomes `Config.StopTimeout=3`; `stop_signal: SIGINT` becomes `Config.StopSignal=SIGINT`. Both are empty or null when not set.
- **Order algorithm** (`order.py`, proposed for the agent):
  - Only containers running before the operation take part.
  - Edges come from `depends_on` (every container of a scaled service) and from `container:<id>` network modes.
  - Start order is topological, ties broken by `StartedAt`, then name. Stop order is its reverse.
  - Dependencies on non-running containers (one-shot `init`) are ignored, and those containers are not started again. A cycle produces a warning and falls back to `StartedAt`.
  - Test stack: stop `worker, sidecar, app, solo, db`; start the reverse, waiting for `db` healthy before `app`.
- **`StartedAt`:** RFC 3339 with ns. It is `0001-01-01T00:00:00Z` when the container was never started. It is the **latest** start: after a manual restart the oldest container moved last. So "reverse start order" means reverse of the last starts.
- **Stop** (`POST /containers/{id}/stop`):
  - Without `t`, the container's `StopTimeout` applies: a SIGTERM-ignoring container was SIGKILLed after 3.3 s (exit 137). `?t=1` overrides it (1.5 s).
  - `StopSignal` SIGINT is honoured (exit 0). An already stopped container answers 304.
  - Docs (https://docs.docker.com/reference/cli/docker/container/stop/): SIGTERM or StopSignal, then SIGKILL after the grace period; the Linux default is 10 s.
- **`network_mode: service:x`:**
  - Starting the sidecar before its target gives 409 (K6).
  - Stopping the target while the sidecar runs is allowed (204). The sidecar keeps only `lo`, even after the target restarts, until the sidecar itself is restarted.
  - So: stop the sidecar first and start it last.

## B2 – waiting after start (tested)

- **Health:**
  - Status goes `starting`, then `healthy` inside `start_period`, then `unhealthy` after retries.
  - `unhealthy` turned `healthy` again once the check passed.
  - Without a healthcheck, only `State.Running` and `State.Status` are available.
- **Crash loop** (`restart=always`, exits 1 after 2 s, sampled every 0.5 s for 20 s):
  - `State.Running` was true in 40 of 40 samples, also with `Restarting=true` (13 samples). `RestartCount` reached 7.
  - The docs say a policy acts only after 10 s of uptime (https://docs.docker.com/engine/containers/start-containers-automatically/), yet this container was restarted.
  - **Proposed rule:** `Status=running`, not restarting, `healthy` when a healthcheck exists, and `RestartCount` and `StartedAt` unchanged for 10 s; up to the per-stack timeout (default 300 s).
- **Stop while Restarting:** 204, and the container stays exited.
- **Manual stop and restart policies:**
  - `always`, `unless-stopped` and `on-failure` stayed exited 15 s after a manual stop.
  - Docs only (not tested): after a daemon restart, `always` starts again and `unless-stopped` does not.
- **Events:** `GET /events` filtered on `event=health_status` gives `Action` `health_status: healthy` and `health_status: unhealthy`. The legacy `status` field is absent at API 1.57.

## B3 – restic in a service container (tested unless marked)

- **Mounts:**
  - Created through the Engine API (`HostConfig.Mounts`): volumes at `/data/volumes/<name>`, binds at `/data/binds<host path>`, all read-only.
  - A path with space, comma and colon, a nested bind and a single-file bind all worked; a write gave EROFS.
  - Backing up the single root `/data` keeps `paths` stable.
- **Capabilities:**
  - With `CapDrop ALL`, root could not read a `0000` file or another user's `0700` directory. The result was a JSON `error` on stderr (`during` is `scan` or `archival`, plus `item`), exit 3, and a snapshot.
  - Adding `DAC_READ_SEARCH` gave exit 0.
- **Host and parent:**
  - The container hostname is random, so the same `--host` is needed for parent selection (run 2 had run 1 as parent).
  - A new `--host` without `--parent` re-read everything (`files_unmodified=0`). An explicit `--parent` from another host gave all files unmodified.
  - The help text says to use `--parent` to avoid a rescan.
- **Tags:** `key=value` tags work. In filters, a comma inside one `--tag` means AND and a repeated `--tag` means OR. Values cannot contain commas.
- **JSON** (docs: https://restic.readthedocs.io/en/stable/075_scripting.html):
  - Keys are omitted when zero or empty.
  - Without `RESTIC_PROGRESS_FPS`, a non-TTY run printed 72 status lines in 7 s. With `RESTIC_PROGRESS_FPS=1`: 5 in 5.9 s.
  - `bytes_done` counts data read, not uploaded: it reached 100 % while the upload was still throttled in B6. The docs say the status "shows the processed files and not the transferred data".
  - `exit_error` carries the code.
- **Exit codes** (docs plus `backup --help`):
  - 0 success.
  - 1 fatal: a missing source, or an unknown `--parent` ("no matching ID found"). No snapshot.
  - 3 unreadable files, snapshot created.
  - 10 repository missing.
  - 11 locked: a backup while the central runs `restic check`, which holds an exclusive lock in 0.20.0. `--retry-lock 30s` then succeeded.
  - 12 wrong password.
  - 130 SIGINT or SIGTERM.
  - 2 (runtime error) was not triggered. Any unknown code is a failure (docs).
- **Cancel:**
  - SIGINT or SIGTERM ended restic in 0.3–0.7 s with exit 130, no snapshot and the lock removed.
  - SIGKILL left a lock. Plain `unlock` kept it; `unlock --remove-all` removed it.
- **Repository lost during the copy** (rclone stopped):
  - restic was still running after 90 s, printing plain-text `retrying` lines on stderr. In a manual probe with no kept log it was still retrying after 373 s.
  - SIGINT then did not end it within 15 s, so SIGKILL was needed and a stale lock was left.
- **`data_added`:** the first backup ≈ the processed bytes; later runs ≈ 6–7 kB. Each snapshot carries its own `summary` (`snapshots --json`).

## B4 – single logical copy (tested)

- **What is written:**
  - The node writes the data snapshot (`/data`, `fw-kind=data`) through append-only rclone.
  - The central writes the metadata snapshot (`/ferryway`: `manifest.json`, `definition/compose.yaml`, `definition/.env`, `docker-description.json`, `fw-kind=meta`). It has the same `fw-stack` and `fw-op` tags and the same host, and is built in a tmpfs.
- **Lookup:**
  - `snapshots --tag fw-op=<id>` returns both, and `find --tag fw-op=<id> manifest.json` finds the manifest.
  - `ls` and `dump --tag fw-kind=meta,fw-op=<id> latest /ferryway/manifest.json` return the manifest byte for byte.
  - `restore latest --tag fw-kind=data|meta,fw-op=<id>` works for both.
- **Parents stay apart:** data takes the previous data snapshot, meta the previous meta (same host, different paths).
- **Encryption:** a marker in `.env` was not found in any raw repository file.
- **Counting** (hard link, symlink, empty file, empty dir, FIFO, single-file bind):
  - The summary has 8 files and 1,370,027 bytes.
  - `stats restore-size` has 31 "files" and 1,370,021 bytes: every node is counted, and hard-linked content once.
  - `files-by-contents` has 7 files.
  - The manifest from `restic ls --json`, computed by the central, has 8 files and 1,370,027 bytes per item. The restored tree (`lstat` walk) matched it per item on files, bytes, dirs, symlinks and others.
  - **Proposed:** the restore test compares against the manifest, not `stats`.
- **Missing metadata:** a data snapshot without a meta sibling is found from tags alone, and the meta can be written later. `restic tag` would rewrite the id, and append-only nodes cannot use it.

## B5 – journal (tested; `journal/main.go`, standard library)

- **Format:** one JSON file per operation in `/state/journal/`, written atomically (temp file, fsync, rename, directory fsync), the same pattern as `agent/internal/state.WriteFileAtomic`.
- **Write order:** the entry is written before any stop; each container is marked before its stop request; the service container's name is recorded before it is created.
- **Kill of the agent during the copy:**
  - The service container kept running.
  - At restart, recovery sent SIGINT, waited 15 s, sent SIGKILL and removed it, then started the stopped containers in reverse order. A container that was stopped before the operation stayed stopped.
  - The outcome was `failed` (interrupted), and the same operation id was refused as a duplicate.
- **Simulated reboot:** the `restart=always` container was already running, so only the other one was started; the exited service container was removed.
- **Torn writes:** 20 kills during continuous rewrites never left a partial file; 12 stale temp files were removed at start.
  - `docker kill` keeps the page cache, so this proves atomicity, not durability.
  - Durability rests on the docs: https://pkg.go.dev/os#File.Sync and https://man7.org/linux/man-pages/man2/rename.2.html. A power-cut test needs a VM.

## B6 – downtime limit (tested; 8 s standing in for 30 min)

- **Timing** (30 MB, 1 MiB/s upload, `db` with a healthcheck plus `app`):
  - stop 2.8 s; copy until the deadline 5.3 s; restic exit after SIGINT 0.7 s (130); start and health 3.0 s.
  - **Real downtime 11.8 s** (earlier runs: 10.5–11.1 s).
- **After the interrupt:** no snapshot, no lock, the stack back up and healthy. The overrun is the interrupt time (at most 15 s, then SIGKILL) plus the start and health wait.
- **What was left:** one unreferenced pack and no index; only the central's prune removes it.
  - The next run re-uploaded the full 30 MB. This matches C4: nothing is reused before the first index flush (every 10 min or 50,000 blobs).
  - After a flush, C4 showed reuse (296 of 403 MiB added). A large first copy can therefore need several runs, each costing a full downtime window.

## Open questions

1. **(owner)** Does the limit count until the copy stops, or until the stack is back up?
2. **(owner)** A first copy bigger than the limit may need several manual runs, each a full downtime window. Accept that, allow a one-off longer limit, or refuse it from the estimate?
3. Daemon restart with `restart=always` is docs only; it needs a VM or a nested daemon.
4. A power loss after fsync was not simulated.
5. The 10 s stability window is a choice. When restic gives up on an unreachable repository by itself is not measured (more than 373 s).
6. `restic check` locks exclusively (exit 11 for backups). Whether `restic snapshots` fails under an exclusive lock is untested.
7. NFS and CIFS volumes mounted read-only in the service container (still stage 4 K4 question 5).
