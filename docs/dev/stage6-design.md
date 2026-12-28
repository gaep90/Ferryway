# Stage 6 design – backup operation (stop, copy, restart)

Contract for stage 6. Behaviour source: specification sections "Backup" (passi, errori, tempo di
fermo, backup a mano), "Agente" (operazioni fisse, container di servizio, diario locale, riavvio
garantito), "Canale agente-centrale" (consegna delle operazioni, log, segreti sul canale),
"Modello dei dati" (stati di un'operazione), "Pianificazione" (blocchi), "Conservazione,
integrità e test di ripristino" (manifest used by the restore test), "Interfaccia web" (Attività).
Message schema: `proto/ferryway/agent/v1/channel.proto` (only additions, below). Evidence:
`spikes/stage6/` checks B1–B6 (scripts, `order.py`, `journal/`, logs in `spikes/stage6/out/`),
`spikes/stage0/REPORT.md` (C1, C4, E1), `spikes/stage4/REPORT.md` (K1, K4, K6). Each B-fact used
here is restated where it is used. The stage 5 design (destinations, rclone, repositories, data
permission) does not exist yet: anything that depends on it is marked **stage 5 assumption**.

## Scope

In:
- The backup operation for one stack, started by hand ("run now"): locks, preparation, stop, copy, restart, health check, close.
- The agent journal and guaranteed restart. Downtime limit, cancel, numbered logs resent after a reconnection, the "outcome unknown" state and resync.
- The copy model: data snapshot from the node, metadata snapshot from the central, catalog rows.
- Activity page with steps and live log; "run now" and the copies list on the stack page.

Out:
- Rounds, schedules, heartbeat, skipped rounds (scheduling stage).
- Alert delivery: hooks are left as TODO functions, as in stage 3.
- Retention, prune, integrity check; restore; secondary destination (phase 3); catalog copy.
- Live-update WebSocket: the pages poll.

Closes acceptance tests:
- P4, manual part: "run now" stops the stack, creates the copy, restarts it and records the downtime. The scheduled part closes with scheduling.
- P5: network of the node unplugged during the copy.
- P6: node restarted during the copy.
- P7: central off during the copy.

## Resolved decisions (10 Dec)

The owner's answers to the questions of the first draft, and points settled from the
specification. The sections below follow them; item 3 (the heartbeat part) and item 4 bind the
scheduling and alerts stages, which own rounds, heartbeat pings and alert delivery.

1. **The downtime limit applies to the copy (owner decision of 10 Dec, as written in the
   specification).** The limit is per stack, default 30 min, counted from the first stop
   request. At the deadline restic is interrupted (SIGINT, 15 s, SIGKILL) and the stack is
   restarted. The restart and the health wait come after the limit and are not cut by it, so
   the real downtime is the limit plus the restic stop (up to 15 s), the start and the health
   wait (up to the health timeout).
2. **Estimate before the first copy (specification).** Before the first copy of a stack, the UI
   estimates the duration from the sizes of its volumes and binds and warns when the estimate
   is over the limit. From that warning the user can raise the limit of that stack (the stack
   setting `downtime_limit_s`), then start the copy.
3. **Stack not healthy after the restart (specification).** The copy stays valid and is
   recorded, but the operation is `failed` (`restart_unhealthy`) with the most severe alert. A
   round pings its external heartbeat only when every stack of the round succeeded, so this
   round sends no ping.
4. **Skipped rounds: one alert while the problem lasts (specification: a repeated problem gives a
   single alert until it is resolved).** A round whose time came while the central was off is
   skipped and never recovered (owner decision of 10 Dec, no grace). The alert is opened once
   and lists every skipped round (schedule and planned time) while the problem lasts; it is not
   repeated for each skipped round, until the problem is resolved.

## Operation lifecycle

States (specification "Modello dei dati"): `waiting`, `sent`, `running`, then one final state:
`succeeded`, `failed`, `cancelled`, `skipped`, or `unknown` (outcome unknown; not final, see below).

| From | Event | To | Locks |
| --- | --- | --- | --- |
| – | "run now" (or a round, later) | `waiting` | none yet |
| `waiting` | dispatcher: node connected, locks free, re-checks pass | `sent` | node + repository taken in the same transaction |
| `waiting` | re-check fails: stack gone, node revoked, stack not on that node | `skipped` (reason) | – |
| `waiting` | cancel | `cancelled` | – |
| `sent` | `OperationAccepted` | `running` | kept |
| `sent` | `OperationRejected` EXPIRED, INVALID, UNKNOWN_TYPE | `failed` (reason) | released |
| `sent` | `OperationRejected` BUSY | `waiting` (retry in 30 s) | released |
| `sent` | `OperationRejected` DUPLICATE | `unknown` (the journal has it; resync will tell) | kept |
| `sent`, `running` | channel closed, or no frame for 90 s | `unknown` | kept |
| `sent`, `running` | a result arrives and cannot be stored, also at the third retry | `unknown` (`result_not_stored`; still retried while the channel is open) | kept |
| `running`, `unknown` | `OperationResult` or a `Resync` entry with an outcome | final state from the outcome | released after the result is stored |
| `unknown` | admin "close as failed" (step-up, typed stack name) | `failed` (detail "closed by an administrator") | released |
| any final | a late result | unchanged; recorded in the audit log | – |
| `sent`, `running` | central restarts | `unknown` (specification "avvio", step 4) | kept |

- **Outcome mapping:**
  - `SUCCEEDED` becomes `succeeded`.
  - `CANCELLED` becomes `cancelled`.
  - `FAILED` and `TIMED_OUT` become `failed`, with `failure_reason` taken from `BackupResult.failure`; `TIMED_OUT` is used only for the downtime limit.
  - An unknown outcome value is `failed`.
- **The delivery deadline (`Operation.deadline_unix_ms`) is separate from the downtime limit.**
  - The delivery deadline is now + 5 min at send. The agent refuses a later arrival (EXPIRED) and never starts it.
  - The downtime limit counts from the first stop request (see "Downtime limit").
- An operation stays `unknown` until the agent reports or an admin closes it; the central never creates a replacement. After 1 h, the alert hook `alerts.operation_unknown(op)` runs (TODO, alerts stage).
- **Incomplete copy** (restic exit 3, B3: the snapshot is written, unreadable paths are reported): the operation is `succeeded` with `warnings > 0`, the copy is `complete=false`, and the hook `alerts.copy_incomplete` runs.
- **Stack not healthy after the restart:** the operation is `failed` with reason `restart_unhealthy`, the copy is recorded as valid (specification: the copy stays valid), and the hook `alerts.stack_not_restarted` (critical, the most severe level) runs. Because the operation failed, a round that contains it sends no external heartbeat ping (scheduling stage; see "Resolved decisions (10 Dec)", item 3).

## Locks (specification "Pianificazione", blocchi)

- Table `resource_lock(resource_type, resource_id, operation_id, mode, acquired_at)`.
  - A node lock is exclusive: one long operation per node (backup, restore, migration, restore test).
  - A repository lock is shared between backups and restores of that repository, and exclusive for prune and check (later stages).
  - Locks are taken in the same transaction that moves the operation to `sent`. They are released only when the operation reaches a final state, never on a timeout. An `unknown` operation keeps its locks.
- Why the repository lock matters: in restic 0.20.0 `restic check` holds an exclusive lock, and a backup started meanwhile fails with exit 11 (B3, tested). `--retry-lock` would wait, but the central must not let it happen.
- **Stale restic lock** (specification error table): when the agent reports `preflight_locked` (exit 11 in preparation), the central runs `restic unlock --remove-all` (full access) only if no other operation is `sent`, `running` or `unknown` on that repository, then creates **one** retry operation (new id, `retry_of`). Plain `unlock` is not enough: a lock from a killed run on another hostname, younger than 30 min, is kept (stage 0 C4, B3). A retry that fails the same way is not retried again.

## Steps

Step rows (`Step.name`): `prepare`, `stop`, `copy`, `start`, `health`, `metadata`, `close`. The
specification's steps map as follows: 1 lock → transition to `sent`; 2 preparation → `prepare`;
3 fermo → `stop`; 4 copia → `copy`; 5 riavvio → `start` + `health`; 6 chiusura → `metadata` + `close`;
7 secondary copy → phase 3. Step state: `pending`, `running`, `done`, `failed`, `skipped`.

1. **prepare (central, stack running).**
   - Refresh the inventory (`inventory`, stage 4).
   - Read the definition (`definition.read`, stage 4; a new definition version only when its hash changes).
   - Check that the repository answers. If it does not exist, the central creates it with `restic init`.
   - Compute the include list from the components (stage 4 include/exclude; system bind paths are never included).
   - Pick the parent: the last data snapshot of the stack in the catalog.
   - Any failure: `failed`, the stack is never touched (specification: "la destinazione non risponde prima del fermo").
2. **prepare (agent, stack running), inside the backup operation.**
   - Validate the parameters against the agent's own inventory (names only, below).
   - Probe the repository from a service container: `restic snapshots --json --tag fw-stack=<id>,fw-kind=data` (every data snapshot of the stack, so a parent written from another host is found).
   - Check that `parent_snapshot_id` is one of the returned ids (or empty).
   - The point is that exit 10 (repository missing), 12 (wrong password), 11 (locked), an unreachable repository and an unknown `--parent` (exit 1, "no matching ID found", B3) would otherwise surface only after the stop.
   - Failure: `OperationResult{FAILED, failure=PREFLIGHT_*, stack_touched=false}`.
   - The lock behaviour of `snapshots` under an exclusive lock is not tested (open question 3).
   - **hot (agent, stack running), 23 Dec, owner decision.** `restic backup --force` tagged `fw-kind=hot`, bounded by `hot_limit_s` (24 h; 0 = no first pass). Every file is read and the new blocks are sent. The hot snapshot is never a copy and never a parent: with 0.20.0 a page written through a memory map while it is dirty does not move the file's times, and a second pass with the hot snapshot as parent stored the old content without an error.
   - After it, `restic diff --json <parent> <hot>` and `restic ls --json` of both: a file with other content and equal mtime, ctime, size and inode means `full_check_reason=hidden_change`; a comparison that fails means `check_failed`.
   - The stack is scanned again before the stop: the first pass may last hours. Failure: `HOT_PASS`, stack never touched.
3. **stop (agent).**
   - Write the journal (below) **before** any stop.
   - Stop in the order computed from labels (B1): only the containers running now, with `POST /containers/{id}/stop` without `t`, so each container's `StopTimeout` and `StopSignal` apply. Docker sends SIGKILL after the grace period (B1: 3.3–3.7 s for `stop_grace_period: 3s`, exit 137); this is the specification's "Docker lo termina".
   - A 304 means already stopped and is accepted.
   - Any other error: restart what was stopped, `failed` (`stop_failed`).
4. **copy (agent).**
   - Service container with restic (below).
   - `--parent <id>` of the last copy, or `--force` for a first copy, the stack's option (`full_check`), `hidden_change` and `check_failed`. Never neither: restic would pick the newest snapshot, the hot one. `--host <node id>` and tags `fw-stack=<stack id>,fw-op=<operation id>,fw-kind=data,fw-node=<node id>`.
   - Backup root `/data`.
5. **start (agent):** always runs (see "Guaranteed restart").
6. **health (agent):** the stability rule (below), timeout per stack (default 300 s).
7. **metadata (central):** after the result, write the metadata snapshot (see "Copy model").
8. **close (central):** Copy row, durations, downtime, release the locks. In a later stage: retention `forget`, catalog copy.

### Specification error table

| Case (specification) | Behaviour | Evidence |
| --- | --- | --- |
| Destination not answering before the stop | `failed` in `prepare`; stack untouched | agent probe; B3 exit codes |
| A container does not stop within its time | Docker sends SIGKILL after `StopTimeout` (default 10 s); continue | B1 |
| restic fails during the copy | restart the stack; `failed` (`copy_failed`, exit code and last error lines) | B3 |
| The central falls during the copy | restic keeps retrying (B3: still running 90 s after the repository went away, and SIGINT did not end it within 15 s). The agent cancels when the repository has been unreachable for `repository_unreachable_grace` (default 5 min) or at the downtime limit, whichever comes first, restarts the stack and keeps the outcome in the journal | B3 §12 |
| restic cannot read some files | snapshot kept, `complete=false`, unreadable paths (first 100 plus a count) | B3 (exit 3) |
| Repository locked by a stale lock | see "Locks" | B3, stage 0 C4 |
| Stack not healthy | most severe alert hook; copy valid; operation `failed`, so no heartbeat ping for the round | B2 |
| Node restarts mid-way | the agent reads the journal at start and restarts the stack | B5 |

A failed backup is never retried automatically (specification). The only automatic retry is the
single stale-lock retry, which happens before any stop.

## Agent: backup operation

### Parameters and validation

The parameters are typed and hold names only. The agent re-reads Docker and refuses with `INVALID`:
- if the stack key is unknown;
- if a volume is not mounted by a container of the stack;
- if a bind path is not a bind source of a container of the stack, or is on the system list (stage 4);
- if a container listed by the central is not in the stack, or the stack has containers the central did not list. In that case the stack changed since the inventory: `failure=STACK_CHANGED`, and the central refreshes the inventory before the next attempt.

### Service container (B3, stage 0 E1)

- Created through the Engine API with `HostConfig.Mounts`, from the agent's own image (restic inside, version fixed).
  - Volumes at `/data/volumes/<volume name>`, binds at `/data/binds<absolute host path>`, all `ReadOnly`.
  - The API needs no escaping: a host path with space, comma and colon, a nested bind and a single-file bind all worked (B3). The snapshot path maps back to the host path by removing the prefix.
- Container settings:
  - `ReadonlyRootfs`, `tmpfs` at `/run/fw` (0700) and `/tmp` (restic cache), `no-new-privileges`.
  - `CapDrop: ALL` and `CapAdd: DAC_READ_SEARCH`. Without it, root cannot read `0000` files or other users' `0700` directories, and restic exits 3 (B3).
  - Network: the same networks as the agent container, so the service container reaches the central's agent port wherever the agent does (**stage 5 assumption**; the checks used a test network).
  - Labels: `io.ferryway.component=service`, `io.ferryway.operation=<id>`. Name: `ferryway-backup-<operation id>` (`-probe` for the preflight).
- Secrets reach the container on stdin into the `tmpfs`. restic is started with `exec`, so it is PID 1 and gets the signals (E1, B3).
- `RESTIC_PROGRESS_FPS=0.5`. Without it a non-TTY `--json` run printed about 10 status lines per second (B3).
- Parsing:
  - stdout: JSON lines. `status` becomes a `Progress` frame, at most one every 2 s. `summary` is the result.
  - stderr: JSON `error` lines become WARN log lines, and are collected as unreadable paths when `during` is `scan` or `archival`. `exit_error` lines carry the code. Plain-text `retrying` lines feed the unreachable-repository timer.
  - Keys are omitted when zero or empty (B3), so parsers default them.
- `bytes_done` is data **read**, not uploaded (B3/B6: it reached 100 % while the upload was still throttled). The UI says "read".
- Exit codes (docs, https://restic.readthedocs.io/en/stable/075_scripting.html; tested in B3 except 2):

  | Code | Handling |
  | --- | --- |
  | 0 | success |
  | 3 | success, `complete=false` |
  | 1 | `copy_failed` |
  | 2 | `copy_failed` |
  | 10 | `preflight_repo_missing` |
  | 11 | `preflight_locked` (seen in preparation) or `copy_failed` |
  | 12 | `preflight_password` |
  | 130 | `cancelled` or `downtime_limit` (whoever sent the signal) |
  | 137, or killed by the agent | the same, plus `stale_lock_possible=true` |
  | other | `copy_failed` |

- **Stopping restic:** SIGINT, wait 15 s, SIGKILL.
  - SIGINT and SIGTERM end restic in under 1 s with exit 130, no snapshot, and the lock removed (B3).
  - SIGKILL leaves a lock (B3).
  - When the repository is unreachable, SIGINT does not end restic within 15 s (B3 §12), so the SIGKILL fallback is required.
- At the end, the service container is removed. Leftovers with that label and name prefix are removed at agent start (see "Recovery").

### Stop and start order (B1, reference implementation `spikes/stage6/order.py`)

- **Containers:** only the containers running before the operation are stopped and started again. A one-shot container that exited (`service_completed_successfully`) is not started again.
- **Edges:**
  - From `com.docker.compose.depends_on` (`service:condition:restart`), applied to every container of a scaled service.
  - From `HostConfig.NetworkMode` `container:<id>`, for single containers. Compose also records `network_mode: service:x` as `x:service_started:true` (B1).
- **Start order:** topological, ties broken by `State.StartedAt` (RFC 3339 with ns), then name. Stop order is its exact reverse.
  - `StartedAt` is the **latest** start, so for stacks without `depends_on`, "reverse start order" means reverse of the last starts (B1).
  - A cycle produces a warning, and the remaining containers follow `StartedAt`.
- **Before starting a container,** each dependency must meet its condition: `service_healthy` means healthy, anything else means running. Each wait counts against the stack's health timeout.
- **Shared namespace:** a container whose network-namespace target was restarted after it (its `StartedAt` earlier than the target's) is restarted. A sidecar left running while its target restarts keeps a dead namespace with only `lo` (B1).

### Health rule (B2)

A container is "up" when:
- `State.Status == "running"` and `State.Restarting == false`;
- `Health.Status == "healthy"` when it has a healthcheck;
- `RestartCount` and `StartedAt` have not changed for a **10 s stability window**.

Facts behind the rule:
- `State.Running` stays true while Docker restarts a crash-looping container (B2: 40 of 40 samples).
- `unhealthy` can turn `healthy` again (B2). So the agent waits until the stack is up or the timeout (default 300 s per stack, specification) expires; it does not fail on the first `unhealthy`.
- Polling every 1 s, plus `GET /events` filtered on `health_status` to react sooner (B2).

At the timeout, the result names each container that is not up, with its status, health, `RestartCount`
and the last health-check output (truncated to 256 bytes; never environment values).

### Guaranteed restart (specification rules 1–4)

- The stack restarts in every case: success, error, downtime limit, cancel, lost channel (the agent carries on alone), agent restart or node restart (journal recovery).
- Only containers the agent stopped (`stopped_by_agent`) are started.
  - A container already running is left alone and logged. After a host reboot, Docker itself starts `restart=always` containers; docs, the daemon was not restarted in the checks (B2).
  - A container that is gone is reported.
- The backup never changes restart policies. A manual stop keeps `always`, `unless-stopped` and `on-failure` containers stopped (B2).

### Journal (B5, `spikes/stage6/journal/`)

- **Location:** `/state/journal/<operation id>.json` on the agent's state volume.
  - Every write is atomic, with the `agent/internal/state.WriteFileAtomic` pattern: temp file, fsync, rename, directory fsync.
  - B5: 20 `docker kill`s during continuous rewrites never left a partial file. Stale temp files are removed at start.
  - Durability after power loss rests on fsync (docs, not tested).
- **Content** (no secrets: no password, no permission, no definition text):

```json
{"format": 1, "operation_id": "…", "kind": "backup", "stack_key": "compose:example",
 "state": "stopping|copying|starting|health|finished", "outcome": "", "failure": "", "detail": "",
 "containers": [{"id": "…", "name": "…", "was_running": true, "stopped_by_agent": true,
                 "restart_policy": "always", "order": 0}],
 "service_container": "ferryway-backup-…", "downtime_deadline": "RFC 3339",
 "stopped_at": "…", "started_at": "…", "healthy_at": "…",
 "result": {"snapshot_id": "…", "summary": {}, "unreadable_count": 0, "restic_exit_code": 0},
 "log_seq": 42, "seq": 17, "updated_at": "…", "reported": false}
```

- **Write order:**
  - The entry exists before the first stop.
  - Each container is marked `stopped_by_agent` before its stop request.
  - The service container's name is written before it is created (B5).
  - A failed journal write before the stop means no stop (`journal_write_failed`).
- **Recovery at agent start,** before the channel opens:
  1. Remove stale temp files.
  2. For each unfinished entry: stop its service container if it is running (SIGINT, 15 s, SIGKILL), then remove it.
  3. Restart the stack (rules above).
  4. Set `outcome=failed`, `failure=INTERRUPTED`.
  - Then remove any other container with the service label and the `ferryway-backup-` name prefix.
  - B5: after a `docker kill` of the agent during the copy, the orphan service container was still running. Recovery stopped it before restarting the stack, left a container that had been stopped before the operation alone, and refused the same operation id again.
- **At most once:** an id present in the journal is answered `DUPLICATE` and never executed again.
  - Ids of fast reads stay in memory (stage 4).
  - Entries are kept until `reported` and at least 7 days, then pruned (at most 500 files).

### Downtime limit (B6)

- **Deadline** = time of the first stop request + `downtime_limit` (per stack, default 30 min, specification).
- **The limit applies to the copy** (owner decision of 10 Dec): it bounds the stop and the copy, not the restart.
- **At the deadline:** stop restic (SIGINT, 15 s, SIGKILL), then restart and health as after any copy. The outcome is `TIMED_OUT`, so `failed` with `downtime_limit`.
- **Real downtime** = `downtime_ms` from the agent: from the first stop request until every container was up (the start of the stability window; `healthy_at` comes 10 s later), or until the starts finished when not healthy; recorded on the copy or operation.
  - B6 (final run): 8 s limit, 11.8 s real (stop 2.8 s, copy 5.3 s, restic exit 0.7 s, start and health 3.0 s); earlier runs gave 10.5–11.1 s.
  - So the real downtime can exceed the limit by up to 15 s plus the start and the health wait (up to the health timeout). This is intended: the restart is never cut short.
- **What an interrupted copy leaves.**
  - B6, cut after about 5 s: the next run uploaded the full 30 MB again; one unreferenced pack stayed, which only the central's prune removes.
  - Stage 0 C4: data is reused only after an index flush (every 10 min or 50,000 blobs); after a flush the next run added 296 of 403 MiB.
  - So with the 30-minute default, an interrupted first copy keeps what was uploaded before its last flush. A large first copy can need several runs, each costing a full downtime window; the estimate below exists to avoid that.
- **Estimate** (specification): before the first copy, the UI estimates the duration as the included bytes (the sizes of the stack's volumes and binds) divided by a throughput.
  - The throughput is observed from the node's past copies (`total_bytes_processed / total_duration`), or a setting (default 20 MB/s) when there is none.
  - It warns when the estimate is over the limit, and offers to raise the limit of that stack (`downtime_limit_s`, admin) before the copy starts.
  - Sizes come from a new fast read `stack.size`: a service container with the same read-only mounts walks the tree and sums `lstat` sizes, without reading data and without a stop.

### Cancel

- Admin "Cancel" sends `Cancel{operation_id}`. The agent acts by step:
  - before the stop: abort, `cancelled`;
  - during the stop: stop no further containers, restart those stopped, `cancelled`;
  - during the copy: stop restic (SIGINT, 15 s, SIGKILL), restart, `cancelled`;
  - during start or health: the restart continues to the end; the outcome is `cancelled` and health is still reported.
- `waiting`: cancelled on the central at once.
- `unknown`: the cancel is queued and sent after the agent's `Resync` if the entry is still running.

### Logs and progress

- Log lines (`LogLines`): per-operation `seq` from 1, level, text ≤ 1 KiB, at most 10,000 per operation (then one "lines dropped" line).
  - Sources: the agent's step messages, restic `error` and `exit_error` lines, and `retrying` lines (at most one per 30 s).
  - Never logged: restic status lines (they become `Progress`), environment values, the password (an exact-match filter drops any line containing it, as a last guard), definition text.
- The agent appends lines to `/state/journal/<id>.log` (JSON lines, fsync at each step boundary) and sends them in batches every 1 s.
  - The central stores them (unique on operation and seq; a duplicate is ignored) and answers `LogAck{seq}` after commit.
  - After a reconnection, `Welcome.log_acks` (exists since stage 3) gives the last stored seq per operation, and the agent resends the rest, including after an agent restart.
- `Progress` (≤ 1 every 2 s) carries the step, percent, bytes and files read, and seconds remaining. It is not stored; the latest value is kept in memory for the Activity page.

## Central: copy model (B4)

- **Two snapshots per copy in the stack's repository, linked by the `fw-op` tag:**
  - **Data snapshot,** written by the node (append-only rclone): `paths=["/data"]`, host = node id, tags `fw-stack`, `fw-op`, `fw-kind=data`, `fw-node`.
  - **Metadata snapshot,** written by the central (full access): `paths=["/ferryway"]`, same host, tags `fw-stack`, `fw-op`, `fw-kind=meta`. Content:
    - `/ferryway/manifest.json`;
    - `/ferryway/definition/…` (the definition version used: Compose files, `.env`, or the Portainer file and variables);
    - `/ferryway/docker-description.json` (stage 4 normalised description).
  - restic encrypts both. B4: a marker in `.env` was not found in any raw repository file.
  - The tree is built on a `tmpfs` in the central container (new compose `tmpfs` at `/run/ferryway/meta`), never on a persistent disk.
- **Parents stay apart:** with the same host and different paths, the data parent is the previous data snapshot and the metadata parent the previous metadata snapshot (B4). The agent passes `--parent` explicitly anyway (B3: a new host without `--parent` re-reads every file; with `--parent` the files are seen unmodified), so a stack moved to another node keeps fast backups.
- **Lookup:**
  - `snapshots --tag fw-op=<id>` returns both.
  - `dump --tag fw-kind=meta,fw-op=<id> latest /ferryway/manifest.json` returns the manifest.
  - `restore latest --tag fw-kind=…,fw-op=<id>` restores either (B4).
- **Manifest** (format 1): format, Ferryway and restic versions, stack id and name, node id and name, operation id, kind, `created_at` (the data snapshot's `backup_end`), `data_snapshot_id`, `definition_version` and sha256, `complete`, `unreadable_count`, `restic_summary` (`total_files_processed`, `total_bytes_processed`, `data_added`, `data_added_packed`), and `items[]`.
  - `items[]` fields: `kind` (volume or bind), `name` (volume name or host path), `path_in_snapshot`, `regular_files`, `regular_file_bytes`, `dirs`, `symlinks`, `other_nodes`.
  - Network volumes (NFS, CIFS) are listed as "recreate only" (specification) with their driver options masked.
- **Counting rules** (B4): the per-item numbers come from `restic ls --json <data id>`, read by the central, with no node work and no downtime.
  - Regular files and their sizes per path (a hard link counts per path).
  - `dirs` excludes the mount point itself.
  - restic's own numbers do not fit: `stats --mode restore-size` counts every node and counts hard-linked content once (31 "files", 1,370,021 bytes, against 8 files, 1,370,027 bytes in B4).
  - **Restore test (phase 3):** walk the restored tree with `lstat` under the same rules and compare `regular_files` and `regular_file_bytes` per item (also dirs, symlinks, others). B4 matched on all fields.
- **Missing metadata:**
  - If the metadata write fails, or the central was down after the node's result arrived through `Resync`, the Copy row gets `status=meta_pending`.
  - A task retries every 10 min and at central start. It also scans each repository written in the last 7 days for data snapshots of a known stack with no meta sibling, found by tags (B4).
  - Retention (later stage) always forgets both ids together. A data snapshot whose `fw-op` is unknown to the catalog raises the "unknown copy" alert (specification); one whose operation is known is completed instead.
  - Retagging the data snapshot is not an option: `restic tag` rewrites the snapshot (new id), and append-only nodes cannot do it.
- **Copy row** (`backup_copy`): id, stack_id, repository_id, operation_id, kind (`scheduled`, `manual`, `pre_restore`, `migration`, `image`; stage 6 writes `manual`), `data_snapshot_id`, `meta_snapshot_id`, `snapshot_time`, `size_bytes` (`total_bytes_processed`), `data_added_bytes`, `file_count`, `complete`, `unreadable_count`, `definition_version_id`, `downtime_ms`, `status` (`ok`, `meta_pending`), `pinned` (later), `created_at`.
  - The data snapshot's own `summary` (restic ≥ 0.17, B3) lets the catalog be rebuilt from the repository.

## Protocol additions (`channel.proto`)

Protocol version stays 1. Additions only, inside the ranges reserved for this stage so that
parallel stages merge cleanly: new `Frame` oneof fields 40–49, new fields of existing messages
200–299, new message and enum names prefixed `Backup`. The schema file is the reference; summary:

```proto
// Frame (agent -> central):        BackupStepEvent backup_step_event = 40;
// Frame (central -> agent):        BackupResultAck backup_result_ack = 41;
// Operation.typed_params:          BackupParams backup = 200;
// OperationResult.typed_result:    BackupResult backup = 200;
// Progress:                        int64 bytes_done = 200; int64 total_bytes = 201; uint64 files_done = 202;
//                                  uint64 total_files = 203; int64 seconds_remaining = 204;
// JournalEntry:                    BackupResult backup = 200; string type = 201;

message BackupParams {
  string stack_key = 1;                    // InvStack.key
  string stack_id = 2;                     // central stack UUID (fw-stack tag)
  repeated string volumes = 3;             // names; each mounted by a container of the stack
  repeated string binds = 4;               // absolute clean host paths; each a bind source of the stack
  repeated string containers = 5;          // container names of the stack as the central knows it
  string repository_url = 6;               // https://<agent endpoint>/repo/<destination uuid>/<repository uuid>/
  string repository_password = 7;          // service container stdin only; never logged, never journaled
  string parent_snapshot_id = 8;           // 64 hex, "" for the first copy
  uint32 downtime_limit_s = 9;             // 0 = 1800
  uint32 health_timeout_s = 10;            // 0 = 300
  uint32 repository_unreachable_grace_s = 11; // 0 = 300
}
message BackupResult { snapshot_id, failure, stack_touched, stopped_at/started_at/healthy_at_unix_ms,
  BackupResticSummary summary, unreadable (first 100), unreadable_count, restic_exit_code (-1: not run
  or killed), stale_lock_possible, repeated BackupContainerState containers, complete, downtime_ms,
  repeated BackupStepEvent steps, repeated string warnings }
message BackupResticSummary { files_new, files_changed, files_unmodified, total_files_processed,
  total_bytes_processed, data_added, data_added_packed, total_duration_s, backup_start, backup_end }
message BackupContainerState { name, was_running, status, health, restart_count,
  last_health_output (<= 256 bytes), up, started_by_agent }
enum BackupFailure { UNSPECIFIED, NONE, PREFLIGHT_REPO_MISSING, PREFLIGHT_LOCKED, PREFLIGHT_PASSWORD,
  PREFLIGHT_UNREACHABLE, PREFLIGHT_PARENT, STACK_CHANGED, JOURNAL, STOP, COPY, REPOSITORY_UNREACHABLE,
  DOWNTIME_LIMIT, CANCELLED, RESTART_UNHEALTHY, INTERRUPTED, SERVICE_CONTAINER, PREFLIGHT_FAILED }
message BackupStepEvent { operation_id, step, state, at_unix_ms, detail }
message BackupResultAck { operation_id }
```

- **Operation types:** `backup` (long, journaled, one per node). `stack.size` (fast read for the
  estimate) is **not** implemented yet; see "Agent implementation" below.
- **Results:** the agent resends `OperationResult` after each reconnection until it gets
  `BackupResultAck`; `Resync` also carries the full result of the 20 most recent unacknowledged
  entries. The central applies a result once: idempotent on the operation id.
- **Secrets:** the password appears only in `BackupParams`. The central never logs frame bodies
  (stage 4 rule). The data permission is tied server-side to the certificate and the running
  operation (stage 5, owner decision of 10 Dec), so no token travels in the repository URL.

## Agent implementation (stage 6 agent track)

Code: `agent/internal/backup` (executor, journal, logs, order, health rule, restic parser, Docker
engine, service-container helper), wired in `internal/ops` (type `backup` goes to a long-operation
runner), `internal/channel` (Resync content, `LogAck`, `BackupResultAck`, heartbeat
`current_operation_id`) and `cmd/ferryway-agent` (journal recovery before the channel opens,
`backup-helper` subcommand). Tests: unit tests with a fake engine; `./dev go-integration-backup`
(real Docker, restic 0.20.0, append-only `rclone serve restic`, objects named `fw-bit-*`).

### Resolved

Technical points settled while implementing (none changes an owner decision):

1. **Admission order:** invalid id, then DUPLICATE (journal file or unacknowledged result in
   memory), EXPIRED (delivery deadline), BUSY (one long operation per node), then the parameters.
   A rejection writes nothing to the journal, so the central may resend the same id after BUSY.
   The delivery deadline is an admission check only; the backup is never cut by it.
2. **INVALID vs STACK_CHANGED:** malformed parameters, an unknown stack key, a volume not mounted
   by the stack, a bind that is not a bind source of the stack or is on the system list, a bind
   that contains the Docker data directory (item 19) and a volume that is not a plain
   local one (item 18) are rejected `INVALID` (nothing journaled). A container list that differs from the live one is
   accepted and ends `FAILED` with `STACK_CHANGED`, stack untouched. Docker unreachable during
   admission: accepted, `FAILED` with `PREFLIGHT_FAILED` (`docker_unreachable`).
3. **Host and tags are built by the agent**, not taken from the central: `--host <node id>` (from
   the enrolment identity) and `--tag fw-stack=<stack_id>,fw-op=<operation id>,fw-kind=data,fw-node=<node id>`.
   The central sends `stack_id` (UUID) instead of free tags.
4. **Repository URL check:** same scheme, host and port (443 by default) as the agent's
   configured central URL, path `/repo/<uuid>/<uuid>/`, no user, query or fragment. The agent's
   configuration refuses a path in the central URL (stage 3 topology); the check still compares the
   base path exactly, so it stays right if that ever changes. restic gets `rest:<url>`.
5. **Preflight probe:** `restic snapshots --json --tag fw-stack=<id>,fw-kind=data` (all data
   snapshots of the stack, not `--latest 1`: a parent written by another host is still found);
   the parent must be one of the returned full ids. Exit 10/11/12 map to `PREFLIGHT_*`, any
   other non-zero exit to `PREFLIGHT_FAILED`, no answer within 2 min to `PREFLIGHT_UNREACHABLE`.
6. **Service containers:** label `io.ferryway.component=service` (the existing label the
   inventory excludes) plus `io.ferryway.operation=<id>`; name `ferryway-backup-<operation id>`
   (`-probe` suffix for the preflight), a prefix distinct from the stage 4 helpers. The leftover
   sweep at start removes only containers with that label **and** that name prefix. Image: the
   agent's own image; networks: the agent container's networks. Mounts read-only, volumes with
   `NoCopy`. tmpfs `/run/fw` (0700, 1 MiB), `/tmp` (restic cache, 1 GiB) and `/state`.
7. **Secrets path (E1):** stdin carries one JSON document (password, central CA, node
   certificate and key). The helper writes the CA and the client PEM to `/run/fw` (0600) and
   execs restic with `--cacert`, `--tls-client-cert` and `RESTIC_PASSWORD` in the exec'd
   environment only (not in `Config.Env`, not on the command line). Environment also sets
   `RESTIC_PROGRESS_FPS=0.5` and `RESTIC_CACHE_DIR=/tmp/cache`.
8. **Abort causes:** cancel, downtime limit, repository unreachable and agent shutdown all end the
   copy the same way (SIGINT, 15 s, SIGKILL); start and health then run on a context none of them
   ends. A copy that finished (exit 0 or 3 with a snapshot) is kept even if a limit fired meanwhile;
   a cancel still makes the outcome `CANCELLED`. Agent shutdown gives `FAILED`/`INTERRUPTED`; the
   process waits up to 2 min for the restart (Docker may kill it sooner; recovery then finishes it).
9. **Repository-unreachable timer:** starts at the first `retrying` line and is reset when a status
   line shows bytes or files read moving, or when no `retrying` line came for a whole grace; the
   copy is interrupted (`REPOSITORY_UNREACHABLE`) when retries started at least a grace ago and the
   last one is more recent than a grace. Measured with restic 0.20.0 against `rclone serve restic`
   1.76.1 (`RESTIC_PROGRESS_FPS=0.5`), server stopped mid-copy: restic keeps printing the same
   status line every 2 s while it retries (reading finished, `bytes_done` = total), so a status line
   cannot reset the timer; the wait between two retries of one blob grew to 41 s within 2 minutes
   (1.5, 1.5, 4, 10, 15, 41, 34 s). So one transient retry followed by a long upload is not aborted.
   Server paused instead (connections accepted, no answer): restic printed no `retrying` line in
   5.5 minutes, so the timer never starts and only the downtime limit ends the copy (open question 10).
10. **Failure precedence:** the first failure wins (stop, copy, abort cause); a cancel always gives
    `CANCELLED`. An unhealthy restart adds the warning `restart_unhealthy` and is the failure only
    when nothing failed before. The central raises the critical alert whenever
    `stack_touched && healthy_at_unix_ms == 0`, whatever the failure code.
11. **Unreadable files** are reported as paths inside the snapshot (`/data/volumes/<name>/…`,
    `/data/binds<host path>/…`), at most 100 (512 bytes each) plus the count; the central maps them
    with the manifest's `path_in_snapshot`.
12. **Journal:** `/state/journal/<id>.json` and `<id>.log`; the copy outcome (snapshot id, summary,
    exit code) is journaled before the restart, so a snapshot made before an agent restart is still
    reported (outcome `FAILED`/`INTERRUPTED`, snapshot id set). Unreadable entries are kept and
    logged, never deleted. Recovery stops only the service container named in the entry.
13. **Logs:** a line is appended to `<id>.log` and fsynced before it is sent, so after a restart
    the numbering continues from the file; lines not acknowledged 60 s after sending are sent again
    on the same connection. Batches of at most 200 lines. Text is one line, at most 1 KiB.
14. **Restart retries:** until the shared deadline the restart retries transient Docker errors
    (only "not found" means gone), starts again a stopped-by-agent container found not running (at
    most 3 starts each), defers a dependant whose dependency failed to start to the next pass, and
    watches a container whose stop request returned an error for min(30 s, timeout / 4), since
    Docker may still complete that stop. A failed journal write before a stop or before creating a
    service container stops the operation (`JOURNAL`); later writes are best effort.
15. **Health polling only:** 1 s polling with the 10 s stability window; the `GET /events`
    shortcut of the design is not used (it would only shorten the wait by up to 1 s).
16. **Dependency waits before a start** use the shared health budget; a dependency that does not
    reach its condition is logged and the container is started anyway (the guaranteed restart
    comes first).
17. **The stack is read again just before the stop**, after the preflight (which may last 2
    minutes), not only at admission. A container started or stopped in between is taken as it is
    now: the cold copy stops what runs, the restart starts only what ran just before the stop (both
    owner decisions). A container added, removed or recreated (new id with the same name) or a
    mount gone ends the run `FAILED`/`STACK_CHANGED`, stack untouched. The new state is journaled
    with the save that precedes the first stop.
18. **Volume kinds:** each volume is inspected at admission and classified as in the stage 4
    inventory (K4). NFS, CIFS and plugin volumes are refused `INVALID` (specification: a network
    volume is not copied, it is saved as how to recreate it). A bind-backed local volume is copied
    when its directory (`Options.device`) passes the bind tests (system list, item 19); its driver
    options are never logged (a CIFS password is readable there). A volume gone ends `STACK_CHANGED`.
19. **Binds that contain Docker's data:** a bind that is an ancestor of the Docker root directory
    (`DockerRootDir`, for example `/var` or `/var/lib`) is refused `INVALID`: copying it would
    take in every other stack's volumes. The stage 4 system list (shared with the inventory) is
    unchanged; the test lives in the backup package. containerd's data directory
    (`/var/lib/containerd`) is not a system folder (owner decision of 11 Dec): a bind on it,
    below it or holding it (Docker's root elsewhere) is copied like any other.
20. **Cancel during admission:** a cancel that arrives while the operation is admitted (the Docker
    scan, up to 60 s) is kept and applied when the run starts: `CANCELLED`, no probe, no stop.
21. **Text in frames is valid UTF-8:** proto3 refuses a string that is not, so every text that
    goes into a frame (log line, step detail, warning, health output, rejection detail) has invalid
    bytes replaced by U+FFFD and is cut on a rune boundary.
22. **Stale lock after the preflight:** a probe that needed SIGKILL (timeout or cancel) sets
    `stale_lock_possible`, since `restic snapshots` holds a lock too.
23. **`stack_touched`** is true as soon as one container is marked stopped-by-agent (journaled before
    its stop request; a request that errors may still complete inside Docker). `stopped_at` is the
    first stop request. **`downtime_ms`** ends when every container was up (the start of the
    10-second stability window, journaled as `up_at`), not when the window confirmed it; without a
    healthy stack it ends when the starts finished.
24. **Recovery of a copy that ended while the agent was down:** the service container's output is
    gone (log driver `none`) but its exit code is read (a wait on a stopped container returns it at
    once, Engine API `POST /containers/{id}/wait`, condition `not-running`). On exit 0 or 3 the
    result carries the warning `copy_outcome_unknown` and no snapshot id: the snapshot tagged
    `fw-op=<id>` exists and the central's orphan scan completes the copy from it.
25. **One Docker scan per stage:** the service container's image and networks are resolved at the
    preflight and reused for the copy, so no scan runs while the stack is down.
26. **Retention and logs:** the journal is pruned after each result acknowledgement too (not only at
    agent start), and an operation leaves the in-memory log book on whichever comes last, the
    result's acknowledgement or the log acknowledgement.
27. **restic in the agent image:** `deploy/agent/Dockerfile` copies `/usr/bin/restic` from
    `restic/restic:0.20.0` (static binary, checked with `ldd`). The image was not built in this
    track.

Not done in this track (open for the integrator): `stack.size` (the estimate read), the
`GET /events` health shortcut, and running the service container from the real agent image
(scratch: the tmpfs mount points under `/run` are created by Docker, not verified on that image).

## Central contract

What the agent sends and expects; the central side of stage 6 (operation catalog, locks, grants,
scheduling, copy rows, metadata snapshot) must follow it.

- **Sending a backup:** `Operation{operation_id (UUID), type "backup", deadline_unix_ms = send + 5 min,
  backup = BackupParams}`. The central fills: `stack_key` and `containers` from its latest inventory
  of the node (every container of the stack, running or not); `volumes` and `binds` from the
  include list (no system paths, no network volumes); `stack_id`; `repository_url` on the same
  host and port as the agent's central URL; `repository_password`; `parent_snapshot_id` (full
  64-hex id of the stack's last data snapshot in the catalog, or ""); the stack settings. The data
  grant (stage 5) must exist before the frame is sent and last until the result.
- **Answers to the operation frame:** `OperationAccepted`, or `OperationRejected` with
  `DUPLICATE` (the id is in the journal: move to `unknown`, resync tells), `EXPIRED`, `BUSY`
  (retry later with the same id), `INVALID` (detail says why), `UNKNOWN_TYPE` (old agent).
- **While running:** `BackupStepEvent` for each transition of `prepare`, `stop`, `copy`, `start`,
  `health` (states `running`, `done`, `failed`, `skipped`; best effort, not resent: the final
  `BackupResult.steps` holds them all); `Progress{step "copy", percent, bytes_done, total_bytes,
  files_done, total_files, seconds_remaining}` at most every 2 s (bytes **read**); `LogLines` with
  `seq` from 1, no gaps, resent until acknowledged — the central stores them (unique on operation
  and seq) and answers `LogAck{operation_id, seq}` with the highest stored contiguous seq.
  `Heartbeat.current_operation_id` names the running backup.
- **Cancel:** `Cancel{operation_id}`; the agent answers through the normal result (outcome
  `CANCELLED`). A cancel that arrives while the agent is still admitting the operation (before
  `OperationAccepted` is sent) is kept and applied before anything is touched. A cancel for
  an id that is neither admitted nor running is ignored.
- **Result:** `OperationResult{outcome, detail, backup = BackupResult}`. Outcome mapping:
  `SUCCEEDED` (failure `NONE`; `complete=false` means restic exit 3), `CANCELLED`, `TIMED_OUT`
  (only `DOWNTIME_LIMIT`), `FAILED` (any other failure). Whenever `snapshot_id` is set, whatever
  the outcome (`RESTART_UNHEALTHY`, `INTERRUPTED` after the copy, a cancel during the restart or
  one that arrived as restic finished), the copy is valid and gets its Copy row and metadata
  snapshot. `steps` lists every transition the agent recorded (also journaled, so a recovered
  result has the steps before the agent restart); the central closes as `failed` any step it still
  has `running` when the result arrives. `stale_lock_possible=true` means restic was killed: the central
  may run `unlock --remove-all` under its own rules. `stack_touched` is true once a stop request may
  have been sent. The warning `copy_outcome_unknown` (agent-restart recovery only) means restic
  ended with exit 0 or 3 while the agent was down: a data snapshot tagged `fw-op=<id>` should exist
  and the orphan scan completes the copy from it. The central answers `BackupResultAck` after
  storing the result; until then the agent resends it after every reconnection.
- **Reconnection:** `Welcome.log_acks` must hold the last stored seq of every operation with
  stored log lines that is not finished on the central side. The agent then sends `Resync`
  (entries `state` `running` or `finished`, `type "backup"`, outcome and, for the 20 most recent,
  the full `BackupResult`), resends the logs after the acknowledged seq and every unacknowledged
  `OperationResult`. An `unknown` operation closes on that result; a `running` entry keeps it
  `unknown` (or `running`) until the result.
- **Data grant (stage 5):** the agent may write to the repository until the downtime limit (and
  15 s more), counted from the first stop, plus the preflight before it. Stage 5 sets the grant's
  `expires_at` to the delivery deadline + 10 min, which is shorter than a 30-minute copy: the grant
  must last at least delivery deadline + preflight (2 min) + the stack's downtime limit + margin,
  or be extended while the operation runs.
- **Agent restart:** an unfinished entry is closed at agent start as `FAILED`/`INTERRUPTED` after
  the stack is restarted; it arrives through `Resync` and the resent result like any other.

## Central

- **Packages:** `operations/` (model, state machine, dispatcher, locks, results, resync, close-by-admin), `backup/` (prepare, parameters, metadata snapshot, manifest, `meta_pending` task), `restic/` (subprocess wrapper with the same exit-code table and JSON parsing as the agent, used for init, unlock, ls, metadata backup and dump).
- **Dispatcher:**
  - Picks the oldest `waiting` operation per node whose locks are free and whose node is connected.
  - Re-checks the stack and the node before sending.
  - One loop per node, woken on enqueue, result and connection.
- **Channel handler** (stage 3): handles `OperationAccepted`, `OperationRejected`, `Progress`, `BackupStepEvent`, `LogLines` (store, then `LogAck`), `OperationResult` (then `BackupResultAck`) and `Resync` (close `unknown` operations from journal entries; send pending cancels). A channel close moves `sent` and `running` operations of that node to `unknown`.
- **Data model** (migrations via `./dev py-migration`; every growing table expires after 180 days, specification):
  - `operation`: id (UUID v7), type, stack_id, node_id, schedule_id (null), requested_by, state, failure_reason, detail, warnings, retry_of, created_at, sent_at, started_at, finished_at, delivery_deadline_at, unknown_since, closed_by.
  - `operation_step`: operation_id, name, state, started_at, finished_at, message.
  - `operation_log`: operation_id, seq, at, level, text; unique on operation_id and seq.
  - `resource_lock` (above), `backup_copy` (above).
  - `stack` gains `downtime_limit_s` (default 1800), `health_timeout_s` (300) and `last_copy_id`.
- **API** (`/api/v1`):
  - `POST /stacks/{id}/backup` (admin): 202 `{operation_id}`. The operation is queued when the node is busy (specification "backup a mano").
  - `GET /stacks/{id}/estimate` (admin): runs `stack.size`, returns bytes, estimate and limit.
  - `GET /operations?state=&type=&stack_id=&node_id=&cursor=` and `GET /operations/{id}` (with steps and the latest progress), for admin and observer.
  - `GET /operations/{id}/logs?after_seq=&limit=` (admin and observer; lines never hold secrets).
  - `POST /operations/{id}/cancel` (admin).
  - `POST /operations/{id}/close` (admin, step-up, typed stack name; only for `unknown`).
  - `GET /stacks/{id}/copies`.
  - Every action goes to the audit log.

## Resolved (central)

Technical points settled while implementing the central side (none changes an owner decision).
Integrator notes are marked **(integrator)**.

1. **Operation model:** the stage 4 `operations` table is extended in place (revision `s6c1`,
   all new columns nullable), not replaced: `failure_reason`, `warnings`, `retry_of`,
   `schedule_id`, `repository_id`, `copy_kind`, `sent_at`, `unknown_since`,
   `unknown_alerted_at`, `cancel_requested_at`, `closed_by`, `result` (safe summary only); revision `0006` (was `s6c3`) adds a partial unique index.
   Steps, log lines, locks and copies live in `db/models_operations.py`. The stored state for
   "waiting" stays `pending` (stage 4 value); the API returns it as `state: "waiting"` and keeps
   `status` for stage 4 clients. **(integrator)** revisions `s6c1`/`s6c2`/`s6c3` have non-numeric ids
   and follow `0003`; renumber them after the merge. *Integrated:* `s6c1` is `0005` (after
   stage 5's `0004`), `s6c2` is gone (see 6), `s6c3` is `0006`. `operations.repository_id` and
   `backup_copies.repository_id` now refer to `repositories.id` (the first without `ON DELETE`:
   repositories were never deleted then, and SQLite does not reflect the option of a key added inline
   by `ADD COLUMN`, which keeps `operations` from being rebuilt; the second `RESTRICT`). Since
   the owner decision of 11 Dec an emptied destination can be deleted with its repositories:
   the delete sets `operations.repository_id` to null itself (`api/destinations.py`).
2. **Routes:** `GET /operations/{id}` moved from `api/stacks.py` to `api/operations.py` (same
   fields plus the stage 6 ones); backups are in `api/backups.py`. One registration line each.
3. **Locks:** a node lock (exclusive) and a repository lock (backup and restore shared, prune
   and check exclusive) are taken when an operation is dispatched and released only on a final
   state, so `unknown` keeps them. A new backup of a stack is refused (`outcome_unknown`) while
   its previous one is `unknown`; the admin may close it as failed (typed stack name, step-up).
4. **Queue:** a backup on a busy or offline node waits (`pending`) up to 12 h, then ends
   `skipped`/`queue_expired`. A second request for a stack that already has a backup waiting or
   running is refused (`backup_already_queued`), not queued twice.
5. **Preparation (stack still running):** fresh inventory (3 min wait), re-check (stack
   present, node not revoked), definition read (the latest saved version is used if the read
   fails, noted in the step), included volumes and binds (locked components such as network
   volumes are never sent), destination reachable and at least 1 GiB free. Any failure ends the
   operation `failed` before the frame is sent, so the stack is never stopped.
6. **Data grant:** created just before the frame is sent, `expires_at` = delivery deadline +
   preflight (2 min) + downtime limit + 10 min margin, ended on the result (or cancel, close,
   rejection). **(integrator)** the grant table and `backup/grants.py` are a stand-in for
   stage 5 (`db/models_grants.py`, revision `s6c2`, same table and columns as the stage 5
   design): delete the stand-in and point `backup/grants.py` at stage 5. *Integrated:*
   `backup/grants.py` calls `destinations.grants` (`granting` around the grant and its commit,
   `create` with the backup's own `expires_at`, `end_for_operation`); a grant stage 5 refuses
   (`repository_busy`, `repository_not_ready`, `grant_mismatch`) fails the backup before the
   frame is sent, stack untouched.
7. **Destinations:** the backup calls only `backup/storage.py` (`ensure_repository`, `space`,
   `restic`). **(integrator)** plug an adapter over stage 5 into `Runtime.backup_storage`;
   until then every backup fails in preparation with `no_destination`, stack untouched.
   *Integrated:* `destinations/backup_storage.py` (`DestinationStorage`, set by the
   application at startup): the stack's destination and repository row, `ensure_repository`
   (a `missing`, `password_mismatch` or `unreachable` repository fails the preparation with
   `repository_missing`, `repository_password` or `destination_unreachable`; a disabled
   destination with `destination_disabled`), free space from `rclone about` (read again when
   older than 10 minutes) and restic through `rclone:DEST:<root>/repos/<id>`, one process per
   call. Messages are generic (no destination path, host or credential).
8. **Repository password:** derived at send time (HKDF label `ferryway/v1/repo-password/<id>`),
   sent only in the frame, never stored, logged or audited; a log line from the agent that
   contains it is stored as "line withheld" instead.
9. **Results:** a result with a snapshot id always records the Copy (also on
   `restart_unhealthy`, `interrupted` after the copy, late cancel), then the metadata snapshot.
   A metadata failure leaves the copy `meta_pending` (retried every 10 minutes and at start);
   the operation's outcome does not change. Running steps still open at the result close as
   `failed`.
10. **Orphan scan:** every 10 minutes, after the metadata retry, snapshots (all of them since
    item 30; data snapshots tagged `fw-kind=data` before) in repositories used in the last 7 days (by a copy or a backup operation)
    without a Copy row: a known, finished operation gets its Copy (this completes the agent's
    `copy_outcome_unknown` recovery; completeness from the stored restic exit code); an
    operation still active or `unknown` is left to its result; an unknown snapshot raises the
    "unknown copy" alert once per central process (an in-memory set, so a restart may repeat it;
    see 21).
11. **Stale lock:** on `preflight_locked` the central runs `restic unlock --remove-all` only
    when no other operation holds the repository lock, then queues one retry (`retry_of`); a
    retry never unlocks again. A result with `stale_lock_possible` gets the same conditional
    unlock, without a retry.
12. **Unknown outcome:** `sent`/`running` become `unknown` when the channel closes, after 90 s
    without frames from the node, or when a `sent` operation passes its delivery deadline.
    `Resync` and resent results close them with the real outcome; a late result after an admin
    close is still recorded (copy included). After 1 h `unknown`, one alert.
13. **Alerts:** `backup/alerting.py` is the interface (`operation_unknown`, `backup_failed`,
    `copy_incomplete`, `stack_not_restarted` (the most severe), `unknown_copy`); the default
    only logs.
    *Integrated (11 Dec):* `Runtime.backup_alerts` is the stage 7 adapter
    (`notify/backup_hooks.py`); the hooks are async, called after the commit, and resolving
    hooks close the alerts (stage 7 design, "Integration").
14. **Retention:** final backup operations, their steps and log lines are deleted after 180
    days (hourly); copies stay with `operation_id` set to null.
15. **First-copy estimate:** the agent has no size read of volumes and binds yet, so
    `GET /stacks/{id}/estimate` returns `included_bytes`/`estimate_s` null; the stack page warns
    before the first copy and shows what the downtime limit covers at the node's observed
    throughput (default 20 MB/s when no copy was measured), with a "raise the limit" action. It
    never shows an invented duration.
16. **Web:** Activity list (`/activity`, filters in the address, 5 s background polling),
    operation page (`/activity/:id`, 2 s polling of the detail and of the log by `after_seq`,
    stopping once the operation is final and the log is complete), stack "Backups" tab and
    backup settings. i18n keys under `activity` and `backup`.
17. **Dispatch and cancel race:** the dispatch claims a queued backup with a compare-and-set
    (`pending` and no cancel request) in the transaction that takes its locks; cancel and the
    queue expiry lock the operation row first (PostgreSQL), so neither finalizes an operation
    that is taking locks. Every early return of the preparation releases the locks, and the
    sweep (every 5 s) and the start free any lock still held by a final operation, except the
    repository lock kept for the first metadata attempt or the stale lock removal.
18. **Admission window:** the agent writes its journal entry after its Docker scan and its
    volume check (each bounded by the 60 s scan timeout, so up to 120 s), so a `Resync` sent
    meanwhile omits the operation. An operation never accepted and absent from a `Resync`
    becomes `unknown` (locks and grant kept) and is sent again with the same id only after its
    delivery deadline + 180 s (fixer, 11 Dec: was 90 s, shorter than the agent's two phases), by the `Resync` or by the sweep once the
    node's current connection has been resynced. A step, log or progress frame of an `unknown`
    operation proves it runs (`OperationAccepted` may have left on the closed connection):
    `running`, with its start time. Nothing is sent on a connection before its `Resync` is
    processed. **(agent track)** listing the operation being admitted as `running` in the
    `Resync` would shorten the wait; the central needs no change for it.
19. **Cancel of an `unknown` operation** is sent at once when the node is connected (it may
    have gone `unknown` through silence on an open connection), and again when a frame or a
    `Resync` shows it still runs.
20. **One open backup per stack** is also a partial unique index on `operations(stack_id)`
    for `type = 'backup'` and the open states (revision `0006`): two concurrent requests give
    one backup and one `backup_already_queued`.
21. **Orphan scan:** a snapshot is known first by (repository, snapshot id), so copies whose
    operation expired (180 days) never raise "unknown copy". A snapshot that names an
    operation is recorded only when its host is the operation's node and its `fw-stack` tag
    its stack; otherwise it is an unknown copy. A scanned copy takes the definition version of
    the operation; a result that arrives later corrects completeness, counts and downtime.
22. **Snapshot ids** from the node or restic are stored (and used as parents) only when they
    are 64 hex characters; otherwise the result gets the warning `invalid_snapshot_id` and no
    copy.
23. **Stale lock removal** waits for the metadata attempt of its operation and holds the
    repository lock exclusively while `unlock --remove-all` runs.
24. **Unsafe folders:** the preparation fails (`unsafe_path`, stack untouched) when an
    included bind folder or bind-backed volume is a system path or contains the data
    directory of Docker (the node's `DockerRootDir`), with the folder to exclude in the
    message; the agent refuses the same paths (agent items 18–19). containerd's data directory
    is an ordinary folder (owner decision of 11 Dec).
25. **Close as failed:** the step-up code is spent and `operation.close` audited in the
    transaction that closes the operation; a close refused because a result arrived spends and
    records nothing.
26. **Estimate:** `GET /stacks/{id}/estimate` is admin only (it goes with "back up now"); the
    stack page asks for it only for administrators.
27. **Operation log page:** after the end, the log is read until three empty pages (about
    6 s), so lines stored just after the result still appear.
28. **(integrator) Central image:** the metadata snapshot needs `restic` in the central image
    (stage 5 adds `COPY --from=restic/restic:0.20.0`; this track does not, to avoid a duplicate)
    and a writable `metadata_dir` (`/ferryway`) under `read_only`: `compose.yaml` now mounts a
    tmpfs there (uid 10001, mode 0700; not tested here, images were not built). Without both,
    every copy stays `meta_pending` and the metadata retry logs the reason. *Integrated:* the
    central image has restic 0.20.0 and rclone 1.76.1 (stage 5) and `compose.yaml` mounts the
    tmpfs (built by `./dev images`, started by `./dev e2e`).
29. **(integrator) Merge:** this file changed on both stage 6 tracks; keep the agent track's
    items and open questions and append this section. `GET /operations/{id}` moved from
    `api/stacks.py` to `api/operations.py`: drop it from `api/stacks.py` if stage 5 touched
    that file.
30. **(fixer, 11 Dec) Copies the node cannot fake.** A node holds a write grant and the
    repository password during its operation, so the central trusts nothing it can write:
    - a result whose snapshot id is already another copy's in the same repository records no
      copy (warning `snapshot_reused`; retention forgets by id, so the new copy would take the
      older one's data with it);
    - the metadata step first lists `fw-op=<op>,fw-kind=data` and requires the reported id there
      with the node as host and the stack's `fw-stack` tag; otherwise the copy row is removed,
      the operation gets the warning `snapshot_not_verified`, `backup.copy_refused` is audited
      and the "unknown copy" alert is raised (a real snapshot of the operation is found again
      by the orphan scan). A copy whose operation was purged is not checked (no id left);
    - an existing metadata snapshot of the operation is adopted only when its `manifest.json`
      names the same data snapshot, operation and definition and its `definition/bundle.json`
      has the catalogue's SHA-256 (both read with `restic dump`); otherwise a new one is written
      and the stray one is left to the orphan scan;
    - the orphan scan lists every snapshot (no tag filter); known are the data and metadata
      snapshot ids of the repository's copies. A metadata snapshot is accepted silently only
      while its copy is `meta_pending` (the central's own write in flight); a second data
      snapshot of an operation that has a copy, any other kind or no tags raise the alert;
    - restic exit 3 is accepted for `backup` only; an incomplete metadata snapshot is
      forgotten at once and the attempt fails (retried).
    The check above runs under the repository lock; since the stage 7 integration the
    database also refuses it (revision `0008`, unique index on `(repository_id,
    data_snapshot_id)`).
31. **Definition-only copy** (owner decision of 11 Dec, replacing the earlier `nothing_to_copy`
    failure). A stack with no volume and no bind folder, or with all of them excluded, still
    gets a copy in every round and on a manual backup. The preparation runs as usual
    (inventory, definition read, repository, free space); then no frame goes to the node and
    the stack is never stopped. The central writes an empty data snapshot itself
    (`metadata.write_empty_data`: the emptied metadata tree, not the agent's `/data`; tags
    `fw-stack`, `fw-op`, `fw-kind=data` and `fw-node`, host = the node id, as the agent tags
    its own), then applies a
    synthesized result through the normal result handler: copy row with `definition_only =
    true` (revision `0012`, a plain `ADD COLUMN`: a batch rebuild of `backup_copies` on SQLite
    would clear `restores.copy_id` through its `ON DELETE SET NULL`), `succeeded`, steps prepare done, stop/start/
    health skipped, copy done with message `definition_only`, no downtime, no grant, the usual
    alerts resolved, then the metadata snapshot with the definition and a manifest with no data
    item. Because a data snapshot exists, retention, the orphan scan, the check and a recovery
    from the repositories treat the copy like any other. The operation stays `pending` (locks
    held) until the result is stored: a crash leaves it queued and the next run reuses the
    snapshot found by its `fw-op` tag. A definition-only copy is never the parent of a data
    copy. A failed write fails the backup before any copy (`restic_failed`,
    `repository_locked`, a storage code or `repository_busy`). The agent still refuses a frame
    with nothing to copy (`INVALID`): the central never sends one. Restore: only mode 3 (the
    whole stack on another node); modes 1 and 2 are refused (`definition_only_copy`), the
    items check is green (`restore.checks.definition_only`) and the `data` step is skipped.
    As for every copy, the operation (and its round item) succeeds before the metadata snapshot
    is written. While that write keeps failing, the copy stays `meta_pending` and holds only the
    empty tree: a restore from it is refused (`restore.checks.copy_meta_pending`, red), but the
    round has already counted it as succeeded and sent its heartbeat (owner question).
    A cancel that arrives while the empty snapshot is written ends the operation `cancelled`;
    the orphan scan then records the snapshot as a definition-only copy (from the operation's
    `definition_only` parameter), as it does for an agent's snapshot written before a cancel.
    Retention never lets these copies push out the newest copy with data (stage 9 design,
    rule `last_with_data`).
32. **(fixer, 11 Dec) Metadata errors.** Any error of a metadata attempt (not only restic,
    storage or file errors) counts as a failed attempt: the step ends `failed`, the copy keeps
    `meta_pending` with a fixed message (only the error type is logged), and one copy's error
    never stops the retry of the others or the orphan scan.
33. **(fixer, 11 Dec) Row locks (PostgreSQL).** Frame handlers, the result, the Resync and the
    sweep's requeue and alert selects read the operation row `FOR UPDATE`, as cancel and close
    do, so a status read before a close commits never overwrites it. The stale-lock removal and
    a backup start both lock the repository row first, so the free check and the exclusive lock
    cannot overlap a start. `unknown_alerted_at` is cleared whenever an operation leaves
    `unknown`: a later unknown period alerts again.

## Web UI (en + it)

- **Activity page:**
  - List of operations: state as text and icon, type, stack, node, requested by, start, duration, downtime; filters by state, type, node and stack; polling every 5 s with `X-Ferryway-Background: 1`.
  - Detail: the step timeline with state and duration of each step; the progress bar labelled "read" (bytes and files read, not uploaded, B3); the live log polled every 2 s with `after_seq` and auto-scroll, with a level filter; the result (snapshot id, size, added, downtime, unreadable files list).
  - Admin actions: "Cancel" with confirmation, and for `unknown` operations "Close as failed" (typed stack name and step-up) with the explanation that the node has not reported.
- **Stack page:**
  - "Back up now" (admin), with the estimate and a warning when it exceeds the downtime limit (with a "raise the limit" action for this stack), and a notice when the node is busy ("queued").
  - Copies list: date, size, added, downtime, complete or incomplete, metadata pending.
  - Settings: downtime limit and health timeout.
- Every error says what happened and what to do, for example "the repository was locked by another process; Ferryway removed the stale lock and retried once".

## Tests

- **Go unit:**
  - Order: `depends_on` parsing, scaled services, `container:` modes, cycles, `StartedAt` ties, non-running dependencies.
  - Health rule, with a fake clock: crash loop, unhealthy then healthy, no healthcheck, timeout.
  - restic JSON parser with omitted keys; exit-code mapping.
  - Journal: atomic write, recovery state machine for each state, duplicate ids, temp cleanup.
  - Cancel and deadline timers; repository-unreachable timer.
  - Parameter validation against an inventory fixture; log sequencing, persistence and resend.
- **Go integration** (real Docker and restic, `fw-bit-*` names, run by `./dev go-integration-backup`): two copies (the second with a parent), a wrong-password preflight and a journal recovery on a busybox fixture stack. Killing the agent process during a copy is left to the E2E tests (P6).
- **Python:**
  - State machine: every row of the lifecycle table, late results, central restart.
  - Locks and the stale-lock retry once; dispatcher re-checks.
  - Resync closing `unknown`; manifest computation from a `restic ls --json` fixture (hard links, symlinks, FIFO, single-file bind); `meta_pending` retry and orphan scan.
  - API roles and step-up; "no password and no definition in logs and API responses" (specification) extended to operation logs. SQLite and PostgreSQL.
- **Web:** Activity list and detail, log polling with `after_seq`, cancel and close dialogs, copies list, catalogue keys present in both languages.
- **E2E** (`./dev e2e`): central, Caddy, rclone (stage 5) and one agent, with a fixture stack (`db` with a healthcheck, `app` depending on it, a `network_mode: service:app` sidecar).
  - **P4 (manual):** "run now" ends `succeeded`. Data and metadata snapshots exist with the same `fw-op`; `dump` of the manifest matches the Copy row; the downtime is recorded; the stack is healthy.
  - **P5:** throttled backup; `docker network disconnect` of the agent container **and** the service container during the copy (restic runs in the service container: cutting only the agent would let the copy finish). The operation goes `unknown` within 90 s, the stack restarts (repository-unreachable grace shortened in the test settings), the network comes back, the outcome arrives through `Resync`, and the agent journal shows one execution (no second stop).
  - **P6:** `docker kill` of the agent during the copy, then `docker start` (stand-in for a node reboot; a real reboot is not possible in CI). The stack restarts at agent start, the orphan service container is gone, and the operation closes as `failed` (`interrupted`).
  - **P7:** stop the central's `app` and `caddy` during the copy. The stack restarts after the grace, then the central starts again; the operation goes from `unknown` to its real outcome, and logs are complete (no gaps in `seq`).
  - Also: cancel during the copy; downtime limit with a short limit and throttled upload; stale lock removed once; incomplete copy (unreadable file).
  - Acceptance tests closed: P4 (manual part), P5, P6, P7.
- **E2E as built (`tests/e2e/backup.py`, 11 Dec).** Differences from the plan above, all
  technical choices recorded here:
  - The fixture is a `db` with a healthcheck and a named volume plus a `web` depending on it with
    a bind folder (no `network_mode` sidecar: the order rules are covered by the Go tests), and a
    standalone container with a volume; no restart policy, so after a node restart only the agent
    starts them again; `stop_grace_period: 1s` (busybox `sleep` ignores SIGTERM).
  - Slow copies come from a `hashlimit` rule in the node engine's FORWARD chain (bytes sent to the
    agent port above 512 KiB/s are dropped) plus fresh random data before each slowed copy; no
    test setting exists in the product.
  - The central never sends `repository_unreachable_grace_s` (agent default 5 min), so P5 and P7
    use the stack's downtime limit of 1 minute (the API minimum) as the bound; the outcome is
    `failed` (`downtime_limit`). The tests assert "failed, stack touched, restarted", not the
    reason.
  - P5 disconnects the agent and the service container from the engine's network (the engine
    itself stays reachable for the test); "one execution" is one stop and one start event per
    container, one journal entry and one operation.
  - P6 runs twice: `docker kill` + `docker start` of the agent, then of the whole node engine
    (power loss; the engines keep `/run` on a tmpfs like a real host, see the e2e README).
  - P7 stops `app` and `caddy` with Compose and starts them again; the session survives.
  - Also covered: P8, P9 and the data part of P3 with the node certificates through the agent port
    during real backups (stage 5 closed them with `./dev py-test-data`); a copy and `restic check`
    after all faults; a copy to an SFTP destination restored with plain restic.
  - Not covered yet: cancel during the copy, the downtime limit on a healthy repository, the
    stale-lock retry and an incomplete copy (unreadable file).

## Timeouts

| What | Value | Where |
| --- | --- | --- |
| Delivery deadline | send + 5 min | central; the agent refuses later |
| Accepted wait | 30 s; then `unknown` if the channel dropped, otherwise keep waiting | central |
| Agent preflight | 2 min | agent |
| Container stop | its `StopTimeout` (Docker default 10 s), then SIGKILL by Docker | Docker (B1) |
| Downtime limit | per stack, default 30 min, from the first stop until restic is interrupted; restart and health come after it | agent (B6) |
| Repository unreachable grace | 5 min (setting) | agent (B3 §12) |
| restic stop | SIGINT, 15 s, SIGKILL | agent (B3) |
| Health | per stack, default 300 s; 10 s stability window | agent (B2) |
| Unknown alert | 1 h | central (hook) |
| Metadata retry | every 10 min and at start | central |
| Progress | ≤ 1 frame every 2 s | agent |
| Log batch | 1 s | agent |

## Open questions

Owner (the earlier questions are answered under "Resolved decisions (10 Dec)"; these two came
from the review and have a default in the code):
1. A bind that contains Docker's data directory (`/var`, `/var/lib`) is refused, so the whole
   backup of that stack fails `INVALID` until the bind is excluded. Alternative: copy it without
   the data directories (restic `--exclude`). Default: refuse.
2. A bind-backed local volume (`type=none,o=bind,device=<dir>`) is copied like a bind when its
   directory is not a system path. Alternative: treat it as "recreate only" like a network volume.
   Default: copy.
3. ~~A stack with nothing to copy gets no copy~~: settled by the owner (11 Dec), it gets a
   definition-only copy (item 31).

Technical:
1. The 5-minute repository-unreachable grace is a proposal. restic was still retrying 90 s after the repository went away (B3 §12) and, in a manual probe with no kept log, still after 373 s; when it gives up on its own is not measured.
2. Daemon restart with `restart=always` during a backup is docs only (B2). A real reboot and power loss after fsync are not tested (B5).
3. Whether `restic snapshots` (the preflight probe) fails with 11 under an exclusive lock is not tested.
4. The 10 s stability window is a choice (B2).
5. ~~NFS and CIFS volumes mounted read-only into the service container~~: settled, they are not
   copied (Resolved item 18).
6. Stage 5 assumptions: repository URL, password delivery, data permission bound to the operation.
7. **restic cache on tmpfs:** the cache lives in the service container's `/tmp` tmpfs, so every
   copy with a parent reads the index and the parent's trees from the repository during the
   downtime. A persistent cache volume (one per node; restic keeps one cache subdirectory per repository,
   restic docs "Caching") would
   shorten it, but needs a lifecycle (creation, size, removal, hidden from the inventory).
8. **`open_by_handle_at`:** the service container keeps `CAP_DAC_READ_SEARCH` (B3), which Docker's
   default seccomp profile pairs with `open_by_handle_at`; with it a compromised restic could open
   files outside its read-only mounts on the same filesystem. Denying it needs a complete custom
   seccomp profile (Docker's default plus one rule) kept in step with the Docker version.
   *Integrated:* the service container now takes the stage 4 profile (`svc.SeccompProfile`:
   Docker's default from the pinned module without `open_by_handle_at` and
   `name_to_handle_at`); `./dev go-integration-backup` passed with it (Engine 29.10).
9. **Frames sent from the run goroutine:** step events and log flushes write on the connection
   from the operation's goroutine (log flush under the log book lock). A write that times out
   (10 s) closes the WebSocket (coder/websocket, see `channel.go`), so later writes fail at once:
   a half-open link adds at most about 10 s once. A send queue with its own writer would remove it.
10. **Repository that accepts connections but never answers:** restic 0.20.0 then prints neither a
    `retrying` line nor moving counters (measured, server paused for 5.5 minutes), so the
    unreachable grace never starts; the downtime limit (default 30 min) is the only bound. An
    upload-stall detector would need a signal restic does not print.
