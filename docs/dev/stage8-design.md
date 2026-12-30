# Stage 8 design – schedules (backup rounds)

Contract for stage 8. Behaviour source: specification sections "Pianificazione" (il giro, quando
un giro o uno stack salta, orari, blocchi, battito, riepilogo), "Backup" (backup a mano, errori),
"Canale agente-centrale" (consegna delle operazioni: re-check before sending), "Centrale" (avvio,
step 4: missed rounds recorded as skipped), "Modello dei dati" (Giro, Voce del giro), "Notifiche e
battito" (events "Giro saltato", "Stack saltato perché il nodo non era raggiungibile", "Riepilogo
di fine giro"), "Perdita del centrale e recupero" (catalog copy after every round), "Interfaccia
web" (Giri page), "Sicurezza" (lesson table: runs lost silently, disabled policy that still runs).

Owner decisions used: one backup at a time on the same node (9 Dec); a round whose time comes
while the central is off is skipped and alerted (9 Dec), never recovered and with no grace
(10 Dec, recorded in `schedule/times.py`); heartbeat call at the end of a round to a configurable
address (1 Dec), only when the whole round succeeded (10 Dec); at most 2 nodes work together in a
round (10 Dec); the maintenance window waits for the rounds in progress (10 Dec); a stack restored
in full or migrated to another node keeps its rounds (10 Dec).

Existing code used as is: `ferryway_central/schedule/times.py` (pure run-time computation, from
the stage 5 preparation line; this stage adds modules next to it in the same `schedule/` package,
no second package). The stage 6 operation queue (`backup/service.py`, `BackupService.request`,
dispatcher, locks), the stage 7 hooks (`ferryway_central/alerts.py`) and ping sender
(`notify/ping.py`), the stage 11 trigger (`recovery/copier.py`,
`CatalogCopier.notify_round_finished`). Anything those stages do not provide yet is listed under
"Integration points" as **needed from stage N**.

No agent or protocol change: a round is a central-side sequence of stage 6 backup operations.

## Scope

In:
- Round model: name, time, days of the week, time zone (default: the installation zone), enabled
  flag, ordered stack list, success and failure ping URLs (sealed).
- Scheduler loop: fires due runs once, records missed runs (central off or stalled) as skipped
  with one alert, follows daylight-saving rules through `schedule/times.py`.
- Run engine: one lane per node, stacks in order inside a lane, at most `max_parallel_nodes`
  (default 2) lanes active per run, skip rules of the specification, following the stage 6
  operations to their outcome (stale-lock retry included).
- End of run: one summary alert, heartbeat ping (success only when every stack succeeded,
  otherwise the optional failure URL), after-run hooks (stage 9 retention `forget`, stage 11
  catalog copy).
- "Run now" for a round (new endpoint) and, on the round and run pages, "Back up now" for a
  single stack (the stage 6 endpoint, unchanged).
- Startup: missed runs, runs interrupted by a central restart, pending pings and hooks.
- Web: Rounds page (list, editor with next-run preview, run history, run detail), "Rounds"
  section on the stack page, i18n en + it.

Out:
- The backup operation itself (stage 6), alert delivery (stage 7), `forget`/`prune`/`check` and
  the maintenance window (stage 9), the catalog copy (stage 11).
- A global cap across overlapping runs (see Resolved 6).
- Live-update WebSocket: the pages poll, as in the other stages.

Closes acceptance tests (phase 1 list, numbered in order):
- **P4, scheduled part:** a scheduled backup stops the stack, creates the copy, restarts it and
  records the downtime (the manual part closed with stage 6).
- **P10:** with the central off at the round time, the round is recorded as skipped, the alert
  goes out and the heartbeat ping is not sent.
- **P11:** two stacks of the same node in the same round never work at the same time.

## Resolved

Technical points settled from the specification and the other stage designs (none changes an
owner decision).

1. **Time zone per round.** `time_zone` is optional in the API; when omitted the round takes the
   installation zone (setting `general.timezone`, stage 2) and the resolved IANA name is stored
   with the round (`ScheduleTimes.parse(..., installation_time_zone=...)`, as the module
   documents). A later change of the installation zone does not move existing rounds; the editor
   shows each round's zone and the settings page says so.
2. **Daylight saving** (specification "orari"; implemented by `schedule/times.py`): a time that
   does not exist runs at the first valid minute after the gap (02:30 Europe/Rome on 28 Mar 2027
   runs at 03:00 CEST); a time that happens twice runs once, at its first occurrence (02:30 on
   31 Oct 2027 runs at 02:30 CEST, never again at 02:30 CET). The day of the week is that of the
   local date the run belongs to. The scheduler checks half-open UTC intervals
   `(checked_until, now]`, so the repeated wall-clock hour never fires twice.
3. **Missed runs, no grace** (owner decision of 10 Dec). The scheduler passes `running_since` =
   the instant its loop started (after the instance lease, stage 2) to `check_runs`; every run
   before it is recorded as a `skipped` run with reason `central_off`, never started late, also
   when the central came back one minute after the time. A stall (no tick for more than 120 s,
   for example the host was suspended) moves `running_since` to the instant the loop resumed, so
   runs during the stall are skipped with reason `central_stalled`.
4. **Runs interrupted by a central restart are not resumed.** A run still `running` at startup
   gets `interrupted_at`. It keeps the operations that were already sent (stage 6 makes them
   `unknown`, the node's `Resync` closes them), but its stacks not yet handed over, and those
   whose operation is still queued in stage 6 or goes back to the queue later (stage 6 requeues
   an operation the agent never journaled), are skipped with reason `central_restarted` and
   alerted: `dispatch_allowed` refuses any not-yet-sent operation of an interrupted run. Starting
   them late would stop stacks at an hour nobody chose; this follows the "never recovered" rule.
5. **One operation per lane, node lock underneath** (owner decision of 9 Dec, P11). The run
   hands the next stack of a node to stage 6 only after the previous one of that node has a
   final state (or is `unknown`, see 9). The stage 6 exclusive node lock is the second layer: it
   also serialises backups of the same node coming from other runs or from "Back up now".
6. **Cap per run** (owner decision of 10 Dec: "in un giro"). At most `max_parallel_nodes` lanes
   of one run are active at the same time; the value is an installation setting (default 2,
   range 1–16). Two runs that overlap each have their own cap; on a shared node the node lock
   still allows one backup at a time.
7. **Lane order.** Lanes are ordered by the position of their first stack in the round; a
   lane is activated when a slot is free, in that order. A lane whose node is unreachable at its
   turn is skipped whole and takes no slot.
8. **Queue wait for round operations: 60 minutes** (setting `schedule.queue_wait_minutes`). A
   round's backup that cannot start because the node is busy with other work (a manual backup, a
   restore, another round) waits in the stage 6 queue at most that long, then ends `skipped`
   (`queue_expired`) with an alert. The stage 6 default (12 h) stays for manual backups. Reason:
   a scheduled stop must not happen hours after its time.
9. **`unknown` operations.** The lane moves on when an operation becomes `unknown` (the node lock
   stays with it, so the next stack of that node waits in the queue or, if the node is
   unreachable at hand-over, is skipped). The run closes when every item is final, or when the
   only items left are `unknown` for more than 60 minutes; these count as not succeeded (no
   success ping). A result that arrives later updates the item (`late=true`) but the run's
   status, summary and ping are not sent again. Stage 6 puts an `unknown` operation that the
   agent never journaled back in its queue with the same id: the item then goes `unknown` →
   `queued`, the 60-minute bound no longer applies, and the operation's original queue deadline
   (Resolved 8) still holds, so a late start ends `skipped` `queue_expired`.
10. **Stale-lock retry is followed.** Stage 6 ends an operation `failed` with
    `preflight_locked` and queues one retry (`retry_of`). The item waits up to 2 minutes for a
    retry operation of its operation; if one appears, the item follows it (`operation_id`
    becomes the retry, `first_operation_id` keeps the original) and only the retry's outcome
    counts. A round where the retry succeeds is a fully successful round.
11. **Incomplete copy makes the round not succeeded** (owner decision of 11 Dec: a copy with
    unreadable files makes the round not succeeded and the heartbeat is not sent). Stage 6 ends
    it `succeeded` (`complete=false`) and already raises the "copia incompleta" alert; the run
    item keeps that state with the "incomplete" badge, but the run counts it as failed (status
    `partial` or `failed`, `count_failed`, summary "failed" count, per-stack outcome
    `incomplete`) and calls the failure URL, never the success URL. The same holds for an item
    whose backup succeeded with no copy recorded (`complete` null: the node reported a
    malformed or another copy's snapshot id): counted as failed, per-stack outcome `failed`,
    "No copy recorded" badge on the run page (review fix of 13 Dec).
12. **"Run now" for a round** starts a `manual` run of the whole list with the same engine and
    rules, also for a disabled round (the disabled flag only stops the clock). Refused with 409
    `run_in_progress` while a run of that round is `running`. A manual run that succeeds sends the
    success ping too (the stacks of the round did all succeed); it is never a subset.
    **"Back up now" for one stack** is the stage 6 endpoint (`POST /stacks/{id}/backup`, copy
    kind `manual`); it belongs to no run and never pings.
13. **Copy kind.** Scheduled runs request `CopyKind.SCHEDULED`, manual runs `CopyKind.MANUAL`;
    both are regular copies for retention.
14. **Overlapping runs of the same round** (a run still going when the next time comes): the new
    scheduled run starts; its stacks still busy are skipped (`stack_busy`, specification).
15. **Re-check before every send** (specification "consegna delle operazioni", lesson "policy
    disabilitata che parte comunque"). At hand-over the run checks the items below; stage 6
    re-checks again right before the frame through `_round_active`, which stage 8 implements as
    `schedule.runs.dispatch_allowed(db, op)`. An operation without `schedule_id` is a manual
    backup: allowed. Otherwise the owning item is found by `operation_id`, then through the
    `retry_of` chain, then as the `handing_over` item of that round and stack (see
    "Hand-over"); an operation with a `schedule_id` and no owner is refused. With an owner: the
    run is `running`, not cancelled and not interrupted (Resolved 4), the round is not deleted,
    for a scheduled run the round is enabled, and the stack is still in the round. Otherwise the
    operation is `skipped` (`round_inactive`) and the item takes the precise reason.
16. **Ping URLs are secrets** (stage 7: push monitors carry a token in the path). Stored sealed
    with the db-secrets key, associated data `schedules:ping_success_url:<id>` and
    `schedules:ping_failure_url:<id>` (the `table:column:row-id` rule, so a catalog restore with
    the same master key opens them). The API returns only `scheme://host[:port]` and a "set"
    flag. Never logged, audited or put in an alert.
17. **Missed runs and the ping.** A round with at least one missed run at a startup check calls
    its failure URL once (not once per missed run); the success URL is never called for it.
18. **Audit prefixes.** Round configuration changes use `schedule.*` (they count as
    configuration changes for the stage 11 debounced catalog copy). Everything about runs uses
    `schedule_run.*` (user "run now" and cancel, automatic start, skip, finish); stage 11 must add
    `schedule_run.` to its `NOT_CONFIG_PREFIXES`, since the end of a round triggers its own copy.
19. **An enabled round has at least one stack.** Deleting the last stack of a round (stage 4
    deletes only `missing` stacks) removes the item and disables the round, audited
    `schedule.update` with detail `auto_disabled_empty`.
20. **Single process.** Only the process holding the instance lease (stage 2) runs the scheduler
    (specification: "li segue un solo processo del centrale"). A unique index on
    `(schedule_id, planned_at)` for scheduled runs makes a double fire impossible anyway.

Settled while building (implementation of this contract; none changes an owner decision):

21. **Migration id.** The merge contract of wave B wins over "numeric id": the revision is
    `s8_0001` with `down_revision = "0006"` (written by hand from the autogenerated draft); the
    integrator re-points it if another stage merges first.
22. **Column `trigger_kind`.** `trigger` is an SQL keyword used in raw CHECK and partial-index
    predicates, so the column of `schedule_runs` is `trigger_kind`; the API field stays
    `trigger`. `schedule_run_items` also has `unknown_since` (start of the 60-minute bound of
    Resolved 9: the item keeps it after stage 6 purges the operation).
23. **Stage 7 hooks on the runtime.** Stage 7 is not in this track's base, so the rounds call
    two hook objects with no-op defaults: `Runtime.schedule_alerts` (`schedule/alerting.py`,
    `ScheduleAlerts`, default `LogScheduleAlerts`: async, called inside the caller's
    transaction, same shapes as the stage 7 functions) and `Runtime.round_ping`
    (`RoundPinger`, the signature of `notify.ping.round_ping`; the default `unwired_ping`
    records `ping_status = failed`, `ping_error = unavailable`, never `sent`). Events raised:

    | Hook | Stage 7 event (specification row) | Severity |
    | --- | --- | --- |
    | `round_skipped(db, name, planned_at)` | `round_skipped` (Giro saltato); also for a run due during the recovery hold (Resolved 33) and a run that could not start (`start_failed`, Resolved 40) | high |
    | `rounds_on_time(db)` | closes `round_skipped` | – |
    | `stacks_skipped_node_unreachable(db, node, names)` | `stack_skipped_node_unreachable` | high |
    | `node_back_for_rounds(db, node_id)` | closes it | – |
    | `backup_skipped(db, stack, node_name, "skipped_<code>")` | `backup_failed` with operation id None (Backup fallito) | high |
    | `round_summary(db, name, …, stacks=[RoundStack(name, outcome, duration_s, downtime_s)])` | `round_summary` (Riepilogo di fine giro) | info |

    `backup_skipped` is raised for the codes in `schedule.model.ALERTED_SKIPS` (stack missing or
    moved, node revoked, restore in progress, stack busy, outcome unknown, not found, queue
    expired, central restarted, request failed). The ping URL check is kept locally
    (`schedule.model.validate_ping_url`, same rule as stage 7's); the integrator may switch to
    stage 7's function and must register the scheduler loop in the stage 7 health worker list.
24. **Service names and files.** The scheduler, the run API and the loop live in
    `schedule/service.py` (`ScheduleService`, on `Runtime.schedules`; no `scheduler.py`): tick,
    `startup()`, `wake()`, `run_now()`, `cancel_run()`, `runs_in_progress()`, `busy()` (the
    stage 9 `RoundsGate`), `wait_idle(timeout)`, `purge()`. Stage 6 wakes it with
    `runtime.schedules.wake()` from `BackupService.kick` (every transition kicks its node),
    debounced to one tick per second. After-run hooks: `schedule.hooks.after_run(callback)`
    (module registry, as the contract says; stage 9 registers `retention.after_round` there and
    removes it at shutdown with `hooks.remove`) runs first, then the hooks of
    `ScheduleService.after_run(callback)`, where the lifespan registers the stage 11 catalog
    copy. A hook receives `FinishedRun(run_id, schedule_id, status, copied_stack_ids)`. Stage 9's
    `MaintenanceService.after_round(stack_ids)` takes the stacks, so it is registered through
    the adapter `hooks.for_stacks(...)` (keep the returned hook to remove it); the adapter does
    not call it when no stack got a copy. `wait_idle(timeout=None) -> None` raises
    `TimeoutError` when a timeout passes: with `busy()` the service matches stage 9's
    `RoundsGate` protocol (`busy() -> bool`, `wait_idle() -> None`) as it is, so the integrator
    sets `runtime.rounds_gate = runtime.schedules` with no adapter.
25. **Startup in setup mode.** The tick does nothing while the master key is missing; the loop
    runs `startup()` (interrupted runs, pings, hooks, first check) once setup is completed, so
    nothing is missed or fired before then.
26. **Reconnect allowance after a start.** A node with no frame yet is also waited for until
    90 s after the scheduler started (as the stage 3 monitor does), so a run due right after a
    restart does not skip nodes that are reconnecting. A lane waiting for its node does not
    take a slot: a later lane may start before it.
27. **Interrupted runs.** Only operations still `pending` in the stage 6 queue are cancelled
    at startup; a `queued` item whose operation was already sent (now `unknown`) is followed,
    so a cancel never reaches a backup that may still run on the node. An unexpected error of
    `BackupService.request` may come after its operation was committed (a lost answer): the
    item stays `handing_over` (the operation has an owner, so `dispatch_allowed` lets it run)
    and the adoption lookup decides after 1 minute: found → followed; none → `skipped`
    `request_failed` with its alert (not back to `pending`, so a request that keeps failing is
    not retried every minute; the service remembers these items in memory, and after a restart
    the startup decides as for any interrupted run). An item whose operation row is gone ends
    `failed` `operation_missing`.
28. **Small additions.** Audit `schedule_run.start` when a run actually starts; `invalid_name`
    (422) for an empty or control-character name; `name_taken` compares names without case:
    the column `name_key` holds the casefolded name (set by a model validator, as
    `users.username_key`) and the partial unique index of live rounds is on it, so two
    concurrent creates or renames to "A" and "a" cannot both pass; the `IntegrityError` of the
    loser is answered 409 `name_taken` like the check.
    Missed runs get `finished_at` and `hooks_done_at` at once (nothing to run after them).
    Runs older than 180 days are purged by the scheduler tick (hourly), not by
    `maintenance.py`.
29. **Web.** The merge contract allows the routes and one navigation entry: the two settings
    sit on the Rounds page (`ScheduleSettingsCard`) instead of the Settings page, and the stack
    page "Rounds" section is the standalone component `components/schedules/StackSchedules.vue`
    (prop `stack-id`) that the integrator mounts in `StackDetailView`.
30. **Stage 6 retry keeps the round's wait.** `_stale_lock_retry` passes the time left until
    the original operation's queue deadline to `request` (a fourth small hunk in
    `backup/service.py`), so a round's retry is bounded by the round's 60 minutes counted from
    the first request, not 12 hours and not 60 minutes again; when no time is left, no retry is
    queued and the `preflight_locked` failure is alerted as when the unlock is refused.
31. **Editor and API details.** Stacks are ordered with up/down buttons (keyboard accessible);
    drag ordering is not built. `schedule_deleted` (409) is returned by "run now" on a deleted
    round only through the service; the routes answer 404 for a deleted round first.
32. **Tests.** The cap test runs 20 seeded completion orders through the database (200 made
    the suite minutes longer). `tests/test_schedules_backup.py` drives "run now" through the
    real application, stage 6 and a fake agent (hand-over racing the dispatch, result, ping).
    E2E (P4 scheduled part, P10, P11) is left to the integrator.

Settled in the review fixes:

33. **Recovery hold** (owner decision of 11 Dec: a central rebuilt from the catalog keeps the
    rounds and the maintenance suspended until an administrator confirms the old central is
    off). Stage 11 owns the state and the confirmation (stage 11 design, Resolved 22); the
    rounds ask the runtime hook `Runtime.recovery_hold` (`recovery/hold.py`,
    `RecoveryHold.held(db) -> bool`, read inside the fire transaction; default `SettingHold`,
    which reads the setting `recovery.hold`; first named `Runtime.rounds_hold` in
    `schedule/hold.py`). While held, each run that comes due is
    recorded `skipped` with reason `recovery_hold`, audited `schedule_run.skip`, with one
    `round_skipped` alert (specification: a round that does not run is recorded and alerted),
    never started late when the hold ends (no grace, as Resolved 3), and with no heartbeat
    ping (the old central may still be pinging the same monitor); `rounds_on_time` is not
    called. A run that closes while held (for example one interrupted at the first start
    after the catalog restore) sets no ping either. "Run now" answers 409 `recovery_hold`. Pending pings and after-run hooks at startup
    (`finisher.recover`) are not held: they belong to runs of before the outage. The same
    hook suspends backups, forget/prune, checks and catalog copies (stage 11 design, Resolved 22); a
    round item whose backup the hold refuses ends `skipped` `recovery_hold`.
34. **Stacks with a copy** (`FinishedRun.copied_stack_ids`): the stacks of the run's items
    whose operation (`operation_id` or, after a followed stale-lock retry,
    `first_operation_id`) has a stage 6 `BackupCopy` row, whatever the item's outcome: stage 6
    records a copy whenever a snapshot exists, also for a failed outcome such as
    `restart_unhealthy`, and stage 9's `forget` must see it.
35. **Deleting a round clears its ping URLs and hints**, so a deleted round's sealed URLs do
    not stay in the database or in the catalog copies. A run that closes after the delete sets
    no ping, and a ping still pending when the round is deleted is recorded `none`, not called.
36. **Stop.** `ScheduleService.close()` sets a closed flag (no new tick, the loop ends), waits
    for the tick in progress (it is never cancelled inside a session), cancels the background
    pings at once, and lets the after-run hooks in progress (stage 9 `forget`, the catalog
    copy) end; the tick and the hooks share one limit of 30 s, then what is left is cancelled
    (the next start sends the pings and runs the hooks again, `hooks_done_at` being empty). The
    lifespan closes the rounds first, before the services a tick calls.
37. **"Run now" right after the setup.** The loop runs `startup()` at its first tick once the
    setup completed; a "run now" may come before it. `startup()` does not interrupt the runs
    this service created (kept in memory), so such a run is not skipped as
    `central_restarted`.

Settled in the second review fixes:

38. **An `unknown` last item keeps the lane's slot** (owner decision of 10 Dec: at most 2 nodes
    work together). A lane whose remaining items are all final or `unknown` stays `active` while
    one of them has been `unknown` for less than 60 minutes and its node is reachable or within
    the 90 s reconnect allowance: the node may still be copying, and its `Resync` tells soon.
    A node away past the allowance gives the slot up (nothing more can be known). The next
    item of the lane is still handed over at once (Resolved 9); only the slot release waits.
39. **A long tick is not a stall; lateness is bounded.** The stall gap counts from the end of
    the previous tick, so a tick slowed by many hand-overs or a busy database does not turn
    the next one into a stall that skips runs due meanwhile. A run found due more than 120 s
    after its time (after such a tick, or a freeze inside one) is recorded `skipped`
    `central_stalled`, never started late: the same bound a stall gives (Resolved 3).
40. **A run that cannot start** (its snapshot of stacks fails on every tick, an error of the
    central) does not stay `running` for ever, which would hold the stage 9 window and make
    "run now" answer 409 for good. 10 minutes after it was created it is recorded `skipped`
    with reason `start_failed`, audited `schedule_run.skip`, with one `round_skipped` alert and
    the failure URL called (as a missed run, Resolved 17), never started late. A run that
    started follows the close rule. `rounds_on_time` looks at the newest skipped run's
    `finished_at` (when its alert was raised), not its `created_at`.
41. **The round re-check during the preparation.** Stage 6 re-checks after the fresh
    inventory read (`_prepare`); a `round_inactive` found there ends the operation `skipped`
    with no `backup_failed` alert, as the same re-check in `_start` and `_send` (a fifth small
    hunk in `backup/service.py`, in `_fail_unsent`). The other preparation failures stay
    `failed` with their alert. The item takes the round's precise reason (not alerted when it
    is the user's own change).
42. **Ping URL rule equals stage 7's.** `validate_ping_url` also refuses a fragment, as
    stage 7's `check_url`, so a stored URL is always one the ping sender accepts.
43. **Test helpers.** Waiting for the background tasks is a test fixture (`idle`), not a
    service method.

## Data model (`db/models_schedules.py`, one migration made with `./dev py-migration`)

Every id is a UUID v7. Growing tables expire after 180 days (specification), hourly purge.

- `schedules`: id, name (1–100 characters, unique among non-deleted without regard to case),
  `name_key` (casefolded name, the unique index, Resolved 28), enabled (bool),
  `at_time` (`HH:MM`, 24 h), `weekdays` (JSON list of 0–6, Monday is 0, sorted, non-empty),
  `time_zone` (IANA name, resolved), `ping_success_url` (sealed, nullable),
  `ping_failure_url` (sealed, nullable), `ping_success_hint`, `ping_failure_hint`
  (`scheme://host[:port]`, nullable), `active_since` (UTC; set at creation, at enable and when
  time, days or zone change), `next_run_at` (UTC, cached for listing; recomputed on save and
  after each fire), created_by, created_at, updated_at, deleted_at.
- `schedule_items`: id, schedule_id, stack_id, position (0…n−1). Unique `(schedule_id,
  stack_id)` (a stack appears once in a round; it may be in several rounds). At most 500 items.
- `schedule_runs`: id, schedule_id, trigger (`scheduled` | `manual`), planned_at (UTC; for a
  manual run the request time), started_at, finished_at, status (`running` | `succeeded` |
  `partial` | `failed` | `cancelled` | `skipped`), reason (`central_off` | `central_stalled` |
  `recovery_hold` | `start_failed` for skipped runs; null otherwise), requested_by (user id or `system`), max_parallel_nodes
  (snapshot), cancel_requested_at, interrupted_at (Resolved 4), counts (`succeeded`, `failed`, `skipped`, `cancelled`,
  `unknown`), ping_kind (`success` | `failure` | null), ping_status (`none` | `pending` | `sent` |
  `failed` | `expired`), ping_error (fixed code from stage 7), ping_attempts, ping_at,
  hooks_done_at, created_at. Partial unique index `(schedule_id, planned_at)` where
  `trigger = 'scheduled'`, on SQLite and PostgreSQL.
- `schedule_run_lanes`: id, run_id, node_id, node_name (snapshot), position, state (`waiting` |
  `active` | `done` | `skipped`), started_at, finished_at. Unique `(run_id, node_id)`.
- `schedule_run_items`: id, run_id, lane_id, position (order in the round), stack_id
  (`ON DELETE SET NULL`), stack_name (snapshot), state (`pending` | `handing_over` | `queued` |
  `running` | `succeeded` | `failed` | `skipped` | `cancelled` | `unknown`), reason (fixed code,
  below),
  operation_id (`ON DELETE SET NULL`: stage 6 purges operations after 180 days),
  first_operation_id, handed_over_at, started_at, finished_at, duration_s, downtime_s, complete
  (nullable bool), late (bool). Index `(state, run_id)`: every tick looks for the open items of
  closed runs (late results).
- No column is added to the stage 6 `operations` table: the run item points to its operation.
  Operation states are named as stage 6 stores them (`pending` is the API's and the
  specification's "waiting").
  Lookups "which run owns this operation" use an index on `schedule_run_items.operation_id`.
- Settings (stage 2 store): `schedule.max_parallel_nodes` (2), `schedule.queue_wait_minutes`
  (60), `schedule.checked_until` (UTC instant up to which the scheduler has looked; exported with
  the catalog, see "Integration points").

Run status at close: `cancelled` when a cancel was requested; `succeeded` when every item
succeeded; `failed` when none did; `partial` otherwise.

## Scheduler (`schedule/scheduler.py`)

- Started by the application lifespan after setup, master key and instance lease, as a loop
  with the shared loop helpers used by stage 7 (pause, stop without cancelling inside a
  database session). Registered as a background worker for the stage 7 health endpoint.
- **Tick every 10 s**, plus `wake()` on round changes and on stage 6 operation transitions.
- One tick: the fire step (1–5) is one transaction, committed before anything else; step 6
  uses short transactions of its own (see "Hand-over"), because `BackupService.request` opens
  and commits its own session and an open write transaction would block it on SQLite.
  1. `now = clock.utcnow()`. If `now − end of the previous tick > 120 s`: stall,
     `running_since = now`. A run found due more than 120 s after its time is missed
     (`central_stalled`) as well (Resolved 39).
  2. For each enabled, non-deleted round: `last_check = max(checked_until, active_since)`;
     `check_runs(times, last_check, now, running_since)`.
  3. Missed runs: insert `skipped` runs (reason `central_off` at startup, `central_stalled`
     after a stall), at most the 100 most recent per round per check, audit
     `schedule_run.skip`, and `alerts.round_skipped(db, name, planned_at)` for each (stage 7 keeps
     one open alert listing them, at most 50). The failure ping of Resolved 17 is queued.
  4. Due runs: insert a `running` run (the unique index ignores a repeat) and start it (below);
     `alerts.rounds_on_time(db)` closes the open `round_skipped` alert when it is at least
     1 minute old (see the stage 7 note under "Integration points"). If two runs of one round
     are due in one window (only possible after a clock jump), only the latest starts and the
     earlier ones are recorded as `central_stalled`.
  5. `checked_until = max(checked_until, now)`, `next_run_at` updated.
  6. Advance every `running` run (see "Run engine").
- A clock that goes back (NTP step) finds nothing until it passes `checked_until` again: nothing
  fires twice. A clock that jumps forward more than 120 s is handled as a stall.
- Creating, enabling, or changing time, days or zone sets `active_since = now`: a round never
  fires for a time before it existed or was enabled.

## Run engine (`schedule/runs.py`)

### Start

1. Snapshot the round's items in order. Group them by the stack's current node into lanes,
   ordered by first position. A stack already deleted gets an item `skipped`
   (`stack_deleted`) without a lane.
2. For each lane, check the node (rule "node reachable" below). An unreachable or revoked node:
   the lane is `skipped`, its items `skipped` (`node_unreachable` | `node_revoked`). One
   `alerts.stacks_skipped_node_unreachable(db, node, [stack names])` per node per run. A node
   that is reachable gets `alerts.node_back_for_rounds(db, node_id)` (closes that alert).
3. Activate lanes in order up to the cap.

### Node reachable

As stage 3 defines it: open channel and a frame in the last 90 s. With no open channel but a
frame less than 90 s ago (the agent is reconnecting), the lane waits and checks again on the next
ticks until 90 s have passed since that frame; then the node is unreachable. A revoked or deleted
node is `node_revoked`.

### Hand-over of the next item of an active lane

Checks in this order (the first that fails decides):

| Check | Item outcome | Alert |
| --- | --- | --- |
| Run cancelled | `cancelled` | none |
| Round deleted | `skipped` `schedule_deleted` | none |
| Scheduled run and round disabled | `skipped` `schedule_disabled` | none |
| Stack no longer in the round | `skipped` `removed_from_schedule` | none |
| Stack deleted | `skipped` `stack_deleted` | none |
| Stack `missing` on its node | `skipped` `stack_missing` | `backup_failed` |
| Stack now on another node (restore or migration) | `skipped` `stack_moved` | `backup_failed` |
| Node revoked | `skipped` `node_revoked` (and the rest of the lane) | `backup_failed` |
| Node unreachable | `skipped` `node_unreachable` (and the rest of the lane) | `stacks_skipped_node_unreachable` |
| A restore of this stack is open (stage 10 parent not final) | `skipped` `restore_in_progress` | `backup_failed` |
| Another long operation open on this stack (migration: later phase; a restore test is waited for, not skipped) | `skipped` `stack_busy` | `backup_failed` |
| `BackupService.request` refuses `backup_already_queued` (previous round or a manual backup still queued or running) | `skipped` `stack_busy` | `backup_failed` |
| `request` refuses `outcome_unknown` | `skipped` `outcome_unknown` | `backup_failed` |
| `request` refuses `restore_in_progress` (stage 10: a restore started between the check and the request) | `skipped` `restore_in_progress` | `backup_failed` |
| `request` refuses `stack_missing`, `node_revoked`, `not_found` | same code | as above |
| Accepted | `queued`, `operation_id` set | – |

`backup_failed` is called as `alerts.backup_failed(db, stack, node_name, None,
reason="skipped_<code>")`: a skipped backup is a backup that did not happen; the alert closes at
the stack's next successful backup (stage 7). The request is
`request(stack_id, "system" | user id, kind=SCHEDULED | MANUAL, schedule_id=round id,
queue_deadline=now + queue_wait)`.

Three short transactions, so that a crash at any point leaves no operation without an owner:

1. Checks above, then the item becomes `handing_over` with `handed_over_at`; commit.
2. `BackupService.request(...)` (its own session and commit).
3. Store `operation_id`, item `queued`; commit. A refusal stores the mapped outcome instead.

An item still `handing_over` after 1 minute (a crash between 1 and 3, or a lost answer) is
resolved on the next tick by looking for an operation of that stack with the round's
`schedule_id` created at or after `handed_over_at`: found → adopted (stored, followed as
usual); none → back to `pending`, or `skipped` `request_failed` when `request` raised
(Resolved 27). At startup the same lookup runs for interrupted runs, and an
operation found is cancelled through stage 6 before the agent port opens (Resolved 4).
`BackupService.cancel` must accept an operation that is `pending` and finalize it without a
node round trip (it does for queued backups; the integrator confirms it holds at startup, before
any node is connected).

### Following the operation

The item mirrors its operation: `pending` → `queued`; `sent`, `running` → `running`; final
states map one to one; `unknown` → `unknown`. On a final state the item takes `finished_at`,
`duration_s` (finished − sent), `downtime_s` and `complete` from the stage 6 copy row, and
`reason` = the operation's `failure_reason` (or, for `skipped` `round_inactive`, the reason the
run computes with the checks above). An operation that ends `skipped` with `queue_expired` or
`restore_in_progress` (stage 10 ends a waiting backup that way) raises `backup_failed` with reason
`skipped_<code>`, as the hand-over refusals do. Alerts for
failures are stage 6's; the run does not raise them again. The stale-lock retry is followed
(Resolved 10).

When the item is final or `unknown`, the lane hands over its next item at once. A lane is `done`
when all its items are final or `unknown`; its slot goes to the next `waiting` lane, except
while its last items are `unknown` and its node is reachable or reconnecting (Resolved 38).

### Cancel

`POST /schedule-runs/{id}/cancel`: `cancel_requested_at` is set; `pending` items become
`cancelled`; `queued` operations are cancelled through stage 6 (`BackupService.cancel`); `sent` and
`running` operations are not touched (each can be cancelled on the Activity page). The run closes
as `cancelled` when its items are final.

### Close

The run closes in the tick where every item is final, or only `unknown` items remain and each has
been `unknown` for 60 minutes. In the closing transaction: status, counts, `finished_at`, audit
`schedule_run.finish`, the summary alert, `ping_status = pending` (or `none`). After the commit:
two background tasks, never inside the scheduler tick: one sends the ping, the other runs the
after-run hooks one after the other in their order (the stage 9 hook may take up to 10 minutes).

## Specification rules and their behaviour

| Specification | Behaviour | Where |
| --- | --- | --- |
| One backup at a time on a node (9 Dec) | one item per lane at a time; stage 6 node lock | Resolved 5 |
| Nodes in parallel, stacks in order per node | lanes in parallel, items in round order | Run engine |
| At most 2 nodes together (10 Dec) | `max_parallel_nodes` per run, default 2 | Resolved 6 |
| A run ends when every stack has an outcome | close rule (with the `unknown` bound) | Close |
| Central off at the round time (9 Dec): skipped, alert, not recovered | `skipped` run, `round_skipped`, no success ping, failure ping once | Scheduler, Resolved 3, 17 |
| Node unreachable at the round time | its stacks `skipped`, `stacks_skipped_node_unreachable`, other nodes go on | Start, hand-over |
| Stack still busy from the previous round | `skipped` `stack_busy` with alert | hand-over |
| Destination unreachable | the stack fails before the stop, with alert | stage 6 preparation (`failed` before the frame; stack untouched) |
| "Esegui adesso" for each round and each stack | round: new endpoint; stack: stage 6 endpoint | Resolved 12 |
| Local times in the chosen zone; DST gap and repeat | `schedule/times.py` | Resolved 1, 2 |
| Times in the database, one process follows them | instance lease, unique index | Resolved 20 |
| Ping only if every stack succeeded (10 Dec); optional failure address | `round_ping` | End of run |
| One summary at the end of a round | `round_summary` | End of run |
| A stack can be in several rounds | items unique per round only | Data model |
| Re-check round, stack, node before every send | hand-over checks + stage 6 `_round_active` | Resolved 15 |

## End of run (`schedule/finish.py`)

- **Summary** (specification "riepilogo"; one-shot, info): `alerts.round_summary(db, name,
  succeeded=, failed=, skipped=, duration_s=, stacks=[RoundStack(...)])`, in the closing
  transaction, for every closed run (scheduled or manual, also `cancelled`), never for a skipped
  (missed) run. Counts: `unknown` counts as failed, `cancelled` as skipped. Per stack: name,
  duration and downtime (stage 7 format, item 24), at most 50 entries (stage 7 list limit).
  Stage 7's `RoundStack` has no outcome per stack: **needed from stage 7** an `outcome` field
  (fixed code rendered through its catalog: succeeded, incomplete, failed, skipped, cancelled,
  unknown), so the summary shows which stacks failed or were skipped, as the specification asks.
- **Ping** (`notify.ping.round_ping(success_url, failure_url, succeeded=...)`, stage 7):
  `succeeded` run (every stack succeeded with a complete copy, Resolved 11) → success URL;
  `partial` or `failed` → failure URL when set; `cancelled`, or a round deleted meanwhile
  (Resolved 35) → nothing. Runs in a background task after the commit (stage 7 retries 3 times: 10 s, 30 s,
  90 s); the result goes to `ping_status`, `ping_error`, `ping_attempts`, `ping_at`.
- **After-run hooks**, for every closed run, once (`hooks_done_at`), in this order: stage 9
  retention `forget` for the stacks of the run that got a copy (Resolved 34; registered with
  `hooks.after_run(hooks.for_stacks(runtime.maintenance.after_round))`), then stage 11
  `CatalogCopier.notify_round_finished()`, so the catalog copy already reflects the forgotten
  copies. A hook that fails is logged and does not stop the next one. Registry:
  `schedule.hooks.after_run(callback)`; the lifespan registers the two.
- `ScheduleService.runs_in_progress()` and `wait_idle()` let the stage 9 maintenance window wait
  for the runs in progress (owner decision of 10 Dec); the service is stage 9's `RoundsGate`
  as it is (Resolved 24).

## Startup

In the lifespan, after stage 6 has marked `sent`/`running` operations `unknown` and before the
agent port accepts connections (specification "avvio", steps 4 and 5):

1. Missed runs: the first tick, with `running_since` = now (Scheduler step 3).
2. Runs still `running`: Resolved 4, `interrupted_at = now`. `pending` items → `skipped`
   `central_restarted`; `handing_over` items → the adoption lookup, then as below; items whose
   operation is still `pending` in the stage 6 queue → stage 6 cancel, item `skipped`
   `central_restarted`. One `backup_failed` per such stack. Items with an `unknown` operation are
   followed as usual.
3. Pings left `pending`: sent when the run finished less than 30 minutes ago, otherwise
   `expired` (a ping hours late would tell the monitor something stale).
4. Closed runs without `hooks_done_at`: hooks run again (both are idempotent).

## API (`api/schedules.py`, `/api/v1`)

Observers read everything except ping URLs (nobody can read those). Admins write. Every write is
audited; `detail` never contains a URL.

| Method and path | Role | Notes |
| --- | --- | --- |
| `GET /schedules` | all | name, enabled, time, days, zone, item count, next run (UTC and local in the round's zone), last run status, ping flags and hints |
| `POST /schedules` | admin | `{name, time, weekdays, time_zone?, enabled, stack_ids[], ping_success_url?, ping_failure_url?}` → 201; audit `schedule.create` |
| `GET /schedules/{id}` | all | detail, items (stack, node, kind, status), next 5 runs, warnings |
| `PATCH /schedules/{id}` | admin | partial; ping URL: omitted keeps, `null` removes, value replaces; audit `schedule.update` |
| `PUT /schedules/{id}/items` | admin | `{stack_ids[]}` in order; audit `schedule.items_update` |
| `DELETE /schedules/{id}` | admin | `{name}` (the typed round name, same field as the other typed-name routes); soft delete; a running run goes on only with what is already sent (Resolved 15); audit `schedule.delete` |
| `GET /schedules/preview?time=&weekdays=&time_zone=` | admin | next 5 runs: `at` (UTC), `local` (ISO with offset), `shifted` (DST gap), `repeated` (the time occurs twice that day; runs at the first) |
| `POST /schedules/{id}/run` | admin | run now → 202 `{run_id}`; 409 `run_in_progress`, 409 `recovery_hold` (Resolved 33); audit `schedule_run.request` |
| `GET /schedules/{id}/runs?before=&limit=` | all | runs newest first |
| `GET /schedule-runs?before=&limit=` | all | runs of every round (Overview "last round") |
| `GET /schedule-runs/{id}` | all | run, lanes, items with operation links |
| `POST /schedule-runs/{id}/cancel` | admin | audit `schedule_run.cancel` |
| `GET /stacks/{id}/schedules` | all | rounds containing the stack, with next run |
| `GET /schedules/settings`, `PATCH /schedules/settings` | all / admin | `max_parallel_nodes` (1–2, the 10 Dec cap), `queue_wait_minutes` (5–720); audit `schedule.settings_update` |

Validation and error codes (422 unless stated): `name_taken` (409), `invalid_time` (not `HH:MM`,
ASCII digits), `invalid_weekdays` (empty, duplicates, outside 0–6), `unknown_time_zone` (not in
the module's zone list; also when the installation zone is broken), `invalid_ping_url`
(`validate_ping_url`, http or https with a host, no fragment, at most 2048 characters), `unknown_stack`,
`duplicate_stack`, `too_many_stacks` (> 500), `empty_schedule` (enabled with no stack),
`schedule_deleted` (409).

Warnings in `GET /schedules/{id}` (shown, never blocking): `same_time_overlap` (a stack is also
in another enabled round with the same next run: the second would skip it as busy),
`no_destination` (the stack has no destination yet, stage 5: its backup will fail in
preparation), `node_not_connected`, `stack_missing`, `more_nodes_than_cap` (informative: "nodes
work 2 at a time").

## Web UI (en + it, keys under `schedules.*`)

- **Rounds** (`/schedules`, spec page "Giri"): list with name, "02:30, Mon–Fri, Europe/Rome"
  (weekday names from the user's language, Monday first), next run (in the round's zone, and in
  the browser's zone when different), enabled switch, last run status (text and icon), "Run
  now" (admin, confirmation saying how many stacks will be stopped). Polling 5 s with
  `X-Ferryway-Background: 1`.
- **Editor**: name; time; day checkboxes with "every day" and "weekdays" shortcuts; zone select
  with search, preset to the installation zone and labelled "installation time zone"; stack
  picker grouped by node with ordering by drag and by up/down buttons (keyboard accessible);
  success and failure ping URLs as write-only fields ("set" badge, "remove"), with a help text on
  push monitors; next 5 runs from `/schedules/preview`, with a note on a shifted day ("02:30 does
  not exist on 28 Mar 2027: runs at 03:00") or a repeated hour ("runs once, at the first
  02:30"); the warnings above.
- **Run history** (round page): planned time, trigger (scheduled or manual, by whom), status,
  duration, counts, ping result ("sent", "failed: timeout", "not configured"). A skipped run says
  "The central was off at 02:30; this run was not started and will not be recovered."
- **Run detail** (`/schedule-runs/:id`): lanes with their node and state; items in round order with
  state, reason text (each code has an en and it text that says what to do, for example
  `stack_busy`: "The previous backup of this stack was still queued or running. Run it now if
  needed."), duration, downtime, incomplete badge, link to the operation on the Activity page,
  "Back up now" (admin, stage 6 endpoint) on items that did not succeed, "Cancel run" while
  running.
- **Stack page**: "Rounds" section with the rounds containing the stack and their next run.
- **Settings**: "Nodes working at the same time in a round" and "Longest wait for a busy node".
- Times shown from UTC values with the round's zone; never computed in the browser from the
  `HH:MM` text alone.

## Integration points

- **Stage 2:** `general.timezone` default; instance lease; `clock.utcnow`; settings store;
  sealing with the db-secrets key.
- **Stage 3:** node reachability from the channel registry (open channel, last frame); revoked
  nodes.
- **Stage 4:** stacks (`status`, `deleted_at`, `node_id`). Stack deletion calls
  `schedule.service.stack_deleted(db, stack_id)` (remove items, Resolved 19).
- **Stage 5:** destination per stack (warning only). A repository under maintenance holds the
  repository lock exclusively; a round's backup waits in the queue (bounded by Resolved 8).
- **Stage 6, needed:**
  - `BackupService.request(..., queue_deadline: timedelta | None = None)`: per-operation queue
    deadline (today a fixed 12 h), stored in the existing `deadline_at` / `params.queue_deadline`.
  - `_round_active(db, op)` calls `schedule.runs.dispatch_allowed(db, op)` (Resolved 15); manual
    backups (no run item) are always allowed.
  - A wake-up call `runtime.scheduler.wake()` after each backup transition (the 10 s tick is the
    fallback).
  - The stale-lock retry keeps `schedule_id` and `copy_kind` (it does today).
- **Stage 7:** `alerts.round_skipped`, `rounds_on_time`, `stacks_skipped_node_unreachable`,
  `node_back_for_rounds`, `backup_failed` (operation id None for skipped items; reason texts for
  the `skipped_*` codes **needed** in its catalog), `round_summary` (`RoundStack.outcome`
  **needed**), `notify.ping.round_ping`, `validate_ping_url`; health endpoint worker list.
  Dedupe note: while `round_skipped` is open, a second outage only extends its list and sends
  nothing new; any round that starts on time closes it, so a later outage opens a new alert.
  Stage 7 cancels an opening delivery still `pending` when its alert closes: a round that starts
  on time within seconds of the startup check could swallow the external `round_skipped`
  message (the web app keeps the alert). So the scheduler calls `rounds_on_time` only when the
  open alert is at least 1 minute old (its delivery worker runs every 5 s); a run that starts on
  time earlier leaves it open until the next on-time run.
- **Stage 9, needed:** a function for `forget` after a round (`retention.after_round(stack_ids)`),
  registered with `schedule.hooks.after_run(schedule.hooks.for_stacks(...))` (a hook receives
  a `FinishedRun`, stage 9's function takes the stack ids); its maintenance window waits on
  `ScheduleService.wait_idle()` (`runtime.rounds_gate = runtime.schedules`). Its window and
  jobs honour the recovery hold (Resolved 33; done in stage 11's Resolved 22). The window itself may reuse `schedule/times.py` (Sunday 05:00 in
  the installation zone) but is not a user round.
- **Stage 10:** a stack restored in full on another node keeps its rounds (items point to the
  stack id); a run in progress skips it as `stack_moved` if it moved mid-run. An open restore
  makes the round skip the stack with `restore_in_progress` (the code stage 10 uses for its 409
  and for a waiting backup it ends); the item counts as not succeeded, so no success ping.
- **Stage 11:** `notify_round_finished()` after every closed run; add `schedule_run.` to
  `NOT_CONFIG_PREFIXES`. Done (stage 11, Resolved 22): the recovery hold state (set by a
  catalog restore, cleared when an administrator confirms the old central is off) behind
  `Runtime.recovery_hold` (`RecoveryHold.held(db)`, Resolved 33). The schedule tables and `schedule.checked_until` are exported (sealed
  URLs stay sealed). After a catalog restore, the first start records the gap since the catalog
  copy as missed runs with one alert: those rounds did not run while the central was lost.
- **Migrations:** one revision made with `./dev py-migration` (numeric id, `int(head) + 1`) on
  top of the merged chain; the integrator re-points `down_revision` if another stage merged first.

## Timeouts and limits

| What | Value | Where |
| --- | --- | --- |
| Scheduler tick | 10 s (plus wake-ups) | central |
| Stall threshold | 120 s without a tick | central |
| Nodes working together per run | 2 (setting, 1–16) | central |
| Queue wait for a round's backup | 60 min (setting, 5–720) | stage 6 queue deadline |
| Reconnect allowance at hand-over | until 90 s after the node's last frame | central |
| Stale-lock retry follow-up | 2 min | central |
| `unknown` items before the run closes | 60 min | central |
| A run that cannot start is recorded skipped | 10 min after it was created | central |
| Lateness of a due run before it counts as missed | 120 s | central |
| Stop: tick in progress and after-run hooks | 30 s together | central |
| Missed runs recorded per round per check | 100 most recent | central |
| Ping retries | 10 s, 30 s, 90 s | stage 7 |
| Pending ping at startup | sent if the run ended < 30 min ago | central |
| Items per round | 500 | API |
| Next runs in the preview | 5 | API |
| Run history | 180 days | hourly purge |

## Tests

- **Python unit and API** (SQLite and PostgreSQL, clock from `clock.set_source`, fake
  `BackupService` with the same `request`/`cancel` signatures and an operation table driven by
  the test):
  - Validation: every error code; zone omitted → installation zone stored; broken installation
    zone refused; ping URL write-only (never in any response, log line, audit detail or alert:
    added to the leak test with a marker token); hints; `PATCH` keep/remove/replace.
  - Scheduler: due run fires once (two ticks in the same minute, unique index under a forced
    race); created or enabled after the time → no fire; disabled → no fire; restart after the
    time → `skipped` `central_off`, one open `round_skipped` listing it, failure URL called once,
    success URL never; restart one minute after the time → still skipped (no grace); stall of
    130 s → `central_stalled`; clock back 1 h → nothing twice; 100-run cap.
  - DST through the scheduler with 10 s ticks across the change: Europe/Rome 02:30 on
    28 Mar 2027 fires once at 01:00 UTC (03:00 CEST); on 31 Oct 2027 fires once at 00:30 UTC
    (02:30 CEST) and not at 01:30 UTC; Australia/Lord_Howe (30-minute shift); a round on
    America/New_York and one on the installation zone Europe/Rome due at the same UTC instant.
  - Run engine: lane grouping and order; one item per lane at a time; **cap**: 5 lanes, cap 2,
    200 seeded random completion orders, the number of active lanes never exceeds 2 and every
    item ends; node unreachable at start (lane skipped, one alert per node, others go on); node
    reconnecting within 90 s (waits, then runs); unreachable at hand-over (rest of the lane
    skipped); each hand-over check row; `queue_expired` with the 60-minute deadline; stale-lock
    retry followed (run `succeeded`, success ping); `unknown` then late result (`late`, no second
    summary or ping); 60-minute close with `unknown`; cancel (pending cancelled, queued cancelled
    through stage 6, running untouched); round disabled or deleted mid-run (queued operations
    refused by `dispatch_allowed`); item removed mid-run; overlapping runs (`stack_busy`);
    incomplete copy makes the run `partial`/`failed` with the failure ping; crash after each of
    the three hand-over transactions (operation adopted, item back to `pending`, or at startup
    cancelled); a lost answer adopted, a request error without operation skipped once; an operation with a
    `schedule_id` and no owner refused; an `unknown` operation requeued by stage 6 (`unknown` →
    `queued`, then `queue_expired` past its deadline); `rounds_on_time` not called for an alert
    younger than 1 minute.
  - End of run: status rule; summary counts and per-stack lines (50 cap); ping matrix
    (succeeded, partial, failed, cancelled, skipped, manual run, no URLs); hooks once and in
    order, again after a restart when `hooks_done_at` is empty.
  - Startup: interrupted run (pending items and queued operations skipped `central_restarted`,
    `unknown` followed); pending ping sent or `expired`.
  - Audit actions and prefixes; stack deletion empties and disables a round; purge after 180 days
    with `operation_id` set null.
- **Web (Vitest):** list and editor (days, zone preset, ordering with buttons, preview notes for
  shifted and repeated times), write-only ping fields, run history and detail texts for every
  reason code, settings card, catalog keys present in en and it.
- **E2E** (`./dev e2e`): central, Caddy, rclone, a ping receiver (a small HTTP server container
  on the test network that records request paths), three node engines with agents (stage 4
  setup), installation zone `Europe/Rome`. Round times are set to the next whole minute plus 2
  in that zone; real clock, no test-only route.
  - **P4 (scheduled part):** a round with the fixture stack. At its time a run starts; the
    operation has `copy_kind=scheduled` and the round's id; the agent journal shows stop, copy and
    start; the copy row has its downtime; the stack is healthy; the run is `succeeded`; the ping
    receiver got the success path once; a `round_summary` alert lists the stack with its
    downtime; the stage 11 catalog state shows a copy with reason `round` after the run.
  - **P10:** a round with a success and a failure URL, and a stage 7 webhook channel pointing at
    the receiver. `docker compose stop app` two minutes before the time, start it one minute
    after. The run is `skipped` (`central_off`) with `ping_kind=failure`; the receiver log has no
    success path, one failure path and the webhook message of `round_skipped` naming the round
    (its delivery `sent`), all checked before the next step; no backup operation exists for the
    stack. Then a second round due 3 minutes later starts on time and `round_skipped` is closed.
  - **P11:** node A with two stacks (throttled upload so each copy lasts at least 20 s), nodes B
    and C with one each, cap 2. On node A the second operation is sent after the first is final,
    and the journal intervals `[stopped_at, healthy_at]` of the two stacks do not overlap; across
    nodes, at no instant more than 2 nodes have an operation `sent` or `running`; C starts only
    after B or A is done. The run is `succeeded`.
  - Also: agent of node C stopped before the run → its stack `skipped` `node_unreachable`, alert
    `stack_skipped_node_unreachable`, A and B succeed, run `partial`, failure
    URL called, no success ping. "Run now" on the round → a `manual` run with `copy_kind=manual`.
  - Acceptance tests closed: P4 (scheduled part), P10, P11.

## Integration (13 Dec)

Stage 8 was built on the wave B base and replayed onto `main` after stage 7 and the web UI
track. Decisions taken there:

1. **Migration:** `s8_0001` became `0009` (down revision `0008`, file
   `0009_backup_rounds.py`); the Alembic line is 0001–0009. Resolved 21 is kept as history.
2. **Alert hooks:** `notify/schedule_hooks.py` (`AlertScheduleHooks`, set as
   `Runtime.schedule_alerts` by the application) maps each hook of the table in Resolved 23
   to the stage 7 function of `ferryway_central.alerts`, `round_skipped` also for
   `recovery_hold` and `start_failed`. The hooks run in the rounds' own transaction; each one
   writes in a savepoint, so a failed alert write is logged (error type only) and never loses
   the run state written before it. `backup_skipped` passes its reason through the stage 7
   code filter (`[a-z0-9_]{1,64}`). The summary maps stage 8's `RoundStack` to stage 7's by
   field name (both carry `outcome`; an incomplete copy is listed as failed).
3. **Reason texts:** the `skipped_<code>` reasons of `ALERTED_SKIPS` have texts under
   `activity.reasons` (en, it), where the alert page and the server messages look up a
   `backup_failed` reason; `notify/catalog.json` regenerated with `./dev alerts-catalog`.
4. **Heartbeat ping:** `Runtime.round_ping` is stage 7's `notify.ping.round_ping` (10 s
   timeout, 12 s deadline, retries after 10, 30 and 90 s; no redirects). The default
   `unwired_ping` stays for runtimes built without the application (it records `unavailable`).
   `schedule.model.validate_ping_url` calls stage 7's `validate_ping_url` and also refuses
   control characters; it raises stage 7's `PingUrlError`. `PingOutcome` is stage 7's
   `PingResult`.
5. **Health:** the scheduler loop (`ScheduleService.run`) is one of the lifespan's background
   tasks, which the health endpoint watches (stage 7 integration item 10): if it ends, 503.
   Shutdown closes the rounds first (Resolved 36), then the other services, then lets the node
   monitor and the alert worker end their run.
6. **Stage 6 hooks:** the two stage 8 hunks in `backup/service.py` (`_fail_unsent`,
   `_stale_lock_retry`) call the async stage 6 alert interface of `main`.
7. **Web:** "Rounds" ("Giri") is the second entry of the sidebar's Work group (`nav.schedules`;
   the old `schedules.nav` key is gone). The stack page shows `StackSchedules` in its Backups
   tab, below the copies. The stage 8 pages use the theme tokens (`muted-foreground`, `border`,
   `card`, `input`, `primary`, `danger`, `warning-ink`) instead of fixed colours.
8. **Still open** (the stage 9 part done at its integration, `docs/dev/stage9-design.md`):
   stage 9 registers `retention.after_round` in the lifespan (`app.py`, before
   `schedules.after_run(_catalog_after_round(catalog))`, with
   `schedule.hooks.after_run(schedule.hooks.for_stacks(...))`, removed with `hooks.remove` at
   shutdown) and sets `runtime.rounds_gate = runtime.schedules`. The recovery hold is wired
   (stage 11, Resolved 22: `Runtime.recovery_hold` reads the setting `recovery.hold`). E2E for P4 (scheduled part), P10
   and P11 is not written yet.

## Open technical points

1. The 120 s stall threshold and the 60-minute queue wait are choices; both are settings or
   constants with tests and can be tuned after the first real nights.
2. The cap counts lanes, not bytes: two nodes with large stacks can still saturate a slow
   destination. Measured throughput per destination (stage 6 records it) could later lower the cap
   automatically.
