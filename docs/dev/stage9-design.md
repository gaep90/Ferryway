# Stage 9 design – retention, prune, integrity check, maintenance window

Contract for stage 9. Behaviour source: specification sections "Conservazione, integrità e test di
ripristino" (conservazione, quando si pulisce, controllo di integrità), "Pianificazione" (blocchi:
cleanup and check wait for backups and restores, and the other way round; cleanup and checks run
after the rounds, in a window of their own), "Backup" (errori: a lock left behind), "Percorso dei
dati e cifratura" (only the central deletes), "Modello dei dati" (Copia, Repository, Operazione),
"Notifiche e battito" (eventi), "Centrale" (azioni con 2FA: deleting a copy by hand), "Sicurezza"
(a compromised node may add fake copies). Phase 1 covers retention and the weekly check. The
monthly restore test is phase 3 and is not part of this stage.

Owner decisions used here:
- Retention is configurable per stack (1 Dec). Each stack sets keep-last N, daily, weekly,
  monthly and yearly. 7/4/6 are only starting values (10 Dec). The defaults are therefore
  0/7/4/6/0.
- "7 daily" means the 7 most recent days that have a copy, not 7 calendar days (10 Dec). The same
  holds for weeks and months (10 Dec).
- Only the central cleans up old copies (4 Dec). Nodes cannot delete (append-only, 1 Dec).
- A periodic integrity check replaces the full backup every 5 copies (4 Dec).
- The maintenance window defaults to Sunday 05:00 in the installation time zone and can be
  changed. It waits for the rounds in progress to end (10 Dec).

Code this stage builds on:
- The pure module `ferryway_central.retention.policy` (`plan_retention`, `RetentionPolicy`,
  `CopyRecord`, `CopyKind`).
- `ferryway_central.schedule.times` (`ScheduleTimes`, `check_runs`).
- The stage 5 maintenance primitives (`snapshots`, `forget <id>…`, `prune`,
  `check --read-data-subset=<n>/8`, `unlock --remove-all`) and the stage 5 repository lock
  (`repositories.maintenance`), which blocks grants.
- The stage 6 operation model, its `resource_lock` table and its copy model.
- The stage 7 alert hooks.
- The stage 11 catalog copier.

In:
- Per-stack retention policy and the installation default.
- Applying retention ("forget") after rounds and in the window, by explicit ids only.
- Reconciliation of catalog and repository: unknown copies, missing copies, leftovers.
- Pinned copies, and deleting a copy by hand.
- The weekly prune.
- The weekly check with a rotating data subset.
- The maintenance window, the central-side maintenance runner and its locks.
- The API and web pages for all of the above.

Out:
- The restore test (phase 3).
- Secondary destinations and `restic copy` (phase 3). The same module will be called once per
  repository there.
- Migration copies and hot pre-copies (phase 2). `plan_retention` already handles them; phase 1
  only ever has `migration_pending=false` and no hot copies.
- Image copies (phase 2; see Resolved 4).
- Rounds themselves (stage 8; the contract is under "Integration points").

Closes acceptance test **P14**: after 8 simulated months the copies expected from 7 daily,
4 weekly and 6 monthly remain. It also extends P17 (no password or definition in logs, alerts or
API answers) to maintenance logs. It keeps P8 and P9 true while maintenance runs.

## Resolved decisions

Owner decisions applied as written. They are not reopened here.

1. **Per-stack counts (owner, 1 and 10 Dec).** `keep_last`, `daily`, `weekly`, `monthly` and
   `yearly`. Defaults are 0/7/4/6/0. Each count is from 0 to 1000 and at least one is above 0.
   These are the `RetentionPolicy` rules.
2. **Periods are the most recent ones that have a copy (owner, 10 Dec).**
   - Days, ISO weeks, months and years are counted in the installation time zone (setting
     `general.timezone`).
   - The copy kept for a period is the last complete copy of that period.
   - `now` plays no part in the periods.
   - A stack whose node is gone therefore keeps its last copies indefinitely: no new copy
     pushes them out.
3. **The catalog decides; deletion is by explicit ids only (specification, retention).**
   - restic never applies a policy (`--keep-*` is never passed) and `forget` is never run with
     `--prune`.
   - A copy the catalog does not know raises an alert. It is never counted and never deleted
     automatically.
4. **Never-forget rules (specification, retention):**
   - the most recent copy;
   - the last successful copy;
   - the last copy with data, when the last successful copy holds the definition only (owner
     decision of 11 Dec: a stack with nothing to copy still gets a copy each round). The
     newest complete regular copy that has data is kept with the reason `last_with_data`
     (else the newest complete copy with data of another kind, else the newest copy with data
     even when incomplete), so empty copies never push out the only copy with data. Otherwise a definition-only copy counts like any other;
   - pinned copies, until someone unpins them;
   - copies made before a restore, for 14 days (14 × 24 h from the snapshot time);
   - migration copies, until the migration is confirmed (phase 2).
   An incomplete copy represents a period only when that period has no complete copy.
5. **Prune runs weekly in the maintenance window. Forget runs after every round and in the
   window (specification "quando si pulisce", owner 10 Dec).** The window waits for the rounds
   in progress.
6. **Weekly check (specification, integrity check).**
   - `restic check` on every repository, run by the central directly against the destination.
     It never goes through a node.
   - `--read-data-subset=n/8` rotates, so each repository is read in full in 8 weeks.
   - An error raises the critical alert `integrity_check_failed` and marks the repository "to
     verify" (`check_failed`, stage 5). Backups go on: stage 5 grants accept `check_failed`.

## Resolved (technical)

Settled here. None of these changes an owner decision.

1. **Maintenance operations are ordinary `operations` rows**, of types `forget`, `prune` and
   `check`, plus the window job's parent type `maintenance` (Resolved 16).
   - Fields: `repository_id` and `stack_id` are set, `node_id` is null, `requested_by` is
     `system` or a user.
   - The specification lists cleanup and check among the operation types, and the Activity page
     shows them without extra work.
   - They never go to an agent. The stage 6 per-node dispatcher and its startup rule ignore
     these central-side types (their `node_id` is null). Stage 10's `restore` parent is
     central-side too and is excluded by its type, since it carries a `node_id`.
   - A central-side runner executes them (see "Maintenance runner").
2. **Copies of kind `image` are not passed to `plan_retention`**, because the module has no
   such kind and raises `ValueError`. In phase 1 they do not exist. In phase 2 they follow the
   migration's own rule.
3. **The time used for retention is the snapshot time, with a check against the central's
   clock.**
   - `backup_copy.retention_time` is the data snapshot's `time`.
   - That time comes from the node, and a compromised node could forge it. So when the snapshot
     time lies outside [operation `sent_at` − 1 h, result received + 1 h] on the central's clock,
     `retention_time` becomes the operation's `started_at` (else `sent_at`). The copy then gets
     the warning `copy_time_mismatch`.
   - The value is set when the copy row is recorded (stage 6 hook), or the first time retention
     sees the row.
   - A forged time can then move a copy by no more than about an hour.
4. **The clock guard.** When `now` is earlier than the newest `retention_time` of the repository
   minus 10 minutes, the forget step is refused (`clock_behind`). It writes nothing and the next
   trigger tries again. A clock set wrongly forward could only shorten the 14 days of
   pre-restore copies. This is accepted: stage 3 already warns about clock skew.
5. **Copy states (`backup_copy.status`, extending stage 6 `ok` | `meta_pending`):**

   | State | Meaning |
   | --- | --- |
   | `forget_pending` | Chosen for removal; the restic call may or may not have happened |
   | `forgotten` | Both of its snapshots are gone |
   | `missing` | The catalog knows it, the repository does not |

   - Only `ok` and `meta_pending` copies are live.
   - The stage 6 parent choice, the stage 10 copy pickers and the stage 11 comparison read live
     copies only.
   - `forgotten` rows stay 180 days for the stack's history (same expiry as operations), then
     the hourly purge deletes them.
6. **A copy is two snapshots, and forgetting them is made restartable.**
   - The copy row becomes `forget_pending` and is committed before restic runs.
   - Both ids (data, and meta when present) go in one `forget` call.
   - The copy becomes `forgotten` when a fresh listing no longer shows either id.
   - A crash between the two steps leaves `forget_pending`, and the next forget step finishes
     the job. So a leftover snapshot of our own never raises a false "unknown copy".
7. **`forget` receives only ids present in the listing taken under the same lock.**
   - restic 0.20.0 exits 1 and removes nothing when any given id is missing. M1 below
     checked this with one known id and one unknown id.
   - Calls carry at most 100 ids each.
   - A failed call is followed by a fresh listing: ids already gone are recorded, and the rest
     stay `forget_pending`.
8. **`meta_pending` copies are counted by the plan but not forgotten in that run.** They are
   deferred (`deferred: meta_pending`) until stage 6 writes their metadata snapshot. This avoids
   racing the metadata retry and leaving a metadata snapshot with no copy.
9. **Copies in use are protected.**
   - A copy chosen by a restore that has started and is not final (stage 10 parent operation)
     is protected, and so is a copy chosen by an open migration (phase 2). This also holds while
     the restore waits for Portainer (stage 10 `waiting_portainer`) and has released its locks.
   - A draft restore plan protects nothing: stage 10 checks the copy again at start
     (`copy_gone`).
   - The plan treats a protected copy as kept (`in_use`), and deleting it by hand is refused.
   - Restores run restic with `--no-lock` (stage 10), so restic's own locks do not protect them.
     The central's repository lock does: the stage 10 parent holds the shared repository lock
     while its children run (see "Locks").
10. **Missing copies.**
    - A live copy whose data snapshot is absent from the listing becomes `missing` and is
      left out of the plan.
    - The repository becomes "to verify" and `integrity_check_failed` is raised (reason
      `copy_missing`, with the count).
    - In an append-only repository only the central, or someone with destination access, can
      remove a snapshot.
    - A copy whose metadata snapshot alone is missing stays live and gets the warning
      `meta_missing`. Stage 6 writes it again only when it is `meta_pending`; stage 9 sets
      `meta_pending` again, so the retry runs.
11. **Unknown copies are stored, so the alert does not repeat every round.**
    - Table `unknown_snapshots`, one row per snapshot. It replaces the in-memory set of
      stage 6 (resolved central item 10/21).
    - Stage 7 key: `repository:<id>:snapshot:<id>`.
    - An administrator can **acknowledge** an unknown copy (it is kept and no new alert is
      raised for it) or **delete** it (step-up, typed stack name). It is never deleted
      automatically.
    - Hostname, tags and paths of an unknown snapshot are attacker-controlled. They are
      cleaned of control characters, cut to 64 characters per value and 20 values, and shown
      as plain text.
12. **Prune is not run on a repository that is to verify or broken** (`check_failed`,
    `missing`, `password_mismatch`, `unreachable`): it is skipped with that reason. Repacking a
    damaged repository can lose more data. Forget is still allowed on `check_failed`, because it
    only removes snapshot files. An administrator can still run prune by hand.
13. **Check outcome classification** (verified for 0.20.0 in M3 below, except unreachable):

    | restic result | Outcome | Repository | Alert | Rotation |
    | --- | --- | --- | --- | --- |
    | exit 0, JSON `summary` with `num_errors` 0 | `passed` | `check_failed` cleared → `ready` | `integrity_check_failed` resolved | advances |
    | exit 1, JSON `summary` with `num_errors` > 0 | `errors` | `check_failed` ("to verify") | critical, with `num_errors` and up to 20 `broken_packs` ids | stays on the same subset |
    | exit 10 | `errors` (`repository_missing`) | `missing` (stage 5) | critical | stays |
    | exit 12 | `errors` (`password_mismatch`) | `password_mismatch` (stage 5) | critical | stays |
    | exit 11 | stale-lock procedure (see "Locks"); still 11 → `not_run` (`locked`) | unchanged | none | stays |
    | exit 1 (or another code) without a `summary`, after the open probe succeeded | `errors` (`check_aborted`) | `check_failed` | critical, with the first safe error line | stays |
    | open probe failed, timeout, destination disabled or `failing` | `not_run` (reason) | unchanged | none | stays |

    - A `check` runs only after a `cat config` probe with a 2-minute timeout has succeeded.
      M3 showed that against an unreachable REST server restic keeps retrying for minutes,
      so without the probe a dead destination would hold the lock until the check timeout.
    - A check that stops without a summary after the repository opened is treated as an error.
      Damaged index or snapshot files may end `check` that way (M7, to test), and calling it
      `not_run` would hide them.
    - If the destination drops during the check, the summary may report read errors. The
      repository is then marked to verify. That is the safe side: the next passing check
      clears it.
14. **Rotation.**
    - Each repository stores `check_subset_next` (1–8) and a bitmask of subsets passed in the
      current cycle.
    - A passing check sets the subset's bit and moves to `n % 8 + 1`. When all 8 bits are set,
      `last_full_read_at = now` and the bitmask resets.
    - `errors` and `not_run` do not advance: the next check reruns the same subset, so the
      alert resolves only once that data reads correctly.
    - An administrator's "read all data" (`--read-data`) that passes sets
      `last_full_read_at`, resets the bitmask and sets `check_subset_next = 1`.
    - restic groups packs by pack id (M2: the 8 groups together held all 14 packs of the test
      repository, with sizes 3, 3, 3, 0, 2, 1, 1, 1), so the 8 groups cover every pack. A pack
      written after its group was read in this cycle is read in the next one. So each pack is
      read at most 16 successful windows after it was written, and every pack present at the
      start of a cycle is read by its end.
    - Prune repacks partly used packs into new pack ids. Their data is then read under the
      group of the new id, possibly a cycle later. M2 checked the partition, not how repacking
      interacts with it (to test with M4).
15. **Catalog repositories are checked too.** "Every repository" includes the stage 11 catalog
    repository of each destination (`<root>/catalog`).
    - The check uses the same rotation and classification, with state key
      `catalog:<destination id>`.
    - Its alert key is `catalog:<destination id>`.
    - It is never pruned here: stage 11 prunes it after each copy.
    - The stage 11 copier and this check share one in-process lock per catalog target.
16. **One job per repository in the window holds the locks across forget → prune → check**, so
    no backup slips in between and the check verifies what prune left.
    - The job is a parent operation of type `maintenance`, which holds the locks.
    - Its three children (`forget`, `prune`, `check`) carry `parent_id` (the column stage 10
      adds) and take no lock themselves. This is the stage 10 rule that children run under
      the parent's locks.
    - The stage 6 sweep frees locks only of final operations, and the parent stays open until
      its last child ends.
    - A single quick-lane forget, a delete by hand and a manual prune or check are one
      operation each and hold their own lock.
    - Every operation of a pass carries `maintenance_pass_id`.
17. **Two lanes.**
    - Quick lane: forget jobs after rounds, manual forget, manual delete. One worker.
    - Heavy lane: window jobs, manual prune or check. `maintenance.parallel` workers,
      default 1.
    - A forget after a round never waits behind a long check of another repository.
18. **Missed window (default).**
    - A window whose time came while the central was off is run late, once, 10 minutes after
      startup, when the newest missed window is less than 6 days old. It is recorded as a pass
      with trigger `late`.
    - Nothing is stopped by maintenance, and a skipped week would delay checks by a week.
      Rounds keep their own rule: they are skipped, never recovered.
    - `check_runs` with the scheduler's `running_since` gives the missed and due windows.
19. **No new alert events.** The specification's event list has no "prune failed" or "window
    missed" event. These problems are shown on the repository, in Activity and on the Overview
    (a "maintenance" card that counts repositories not checked for 14 days or whose last
    prune failed).
20. **Audit actions.**
    - Automatic work: `maintenance.forget`, `maintenance.prune`, `maintenance.check`,
      `maintenance.pass`, `maintenance.unlock`. Stage 11 does not count `maintenance.*` as
      configuration changes.
    - User actions: `stack.retention`, `retention.default`, `settings.maintenance_window`,
      `copy.pin`, `copy.unpin`, `copy.delete`, `unknown_snapshot.acknowledge`,
      `unknown_snapshot.delete`, `repository.check`, `repository.prune`,
      `stack.retention_apply`. These count as configuration changes for stage 11 and trigger a
      catalog copy. The window change is not named `maintenance.*`, because stage 11 excludes
      that prefix.
    - "Run maintenance now" is audited `maintenance.run`: it changes no configuration, and the
      pass it starts triggers its own catalog copy at its end.
    - Details hold ids and counts only.
21. **Policy changes do not delete at once.**
    - A `PUT` of a policy only saves it. The copies go at the next forget of that repository:
      after the stack's next round, in the window, or with "apply now".
    - The form shows a preview. When the preview forgets a copy that the current policy keeps,
      saving needs the typed stack name (specification: every action that deletes asks for the
      name).
    - A policy change does not ask for the step-up code: the specification's step-up list
      names deleting a copy by hand, not policies.
22. **Deleting a copy by hand** (in the specification's step-up list) is part of this stage.
    - It needs the admin role, step-up and the typed stack name.
    - It is refused for a pinned copy (`copy_pinned`), for a copy that the current plan keeps
      as most recent, last successful or last with data (`copy_protected`), and for a copy in use
      (`copy_in_use`).
    - Otherwise a quick-lane forget for that one copy is queued. The space is freed at the next
      prune.

### Resolved while building (deviations and additions)

Recorded by the implementation; none changes an owner decision.

23. **Package.** `ferryway_central/maintenance.py` became the package `maintenance/` (the purge code
    is unchanged in `__init__.py`). New modules: `forget`, `plan`, `check`, `prune`, `locks`,
    `service` (runner, lanes, window, passes), `restic` (one runner and the access interface),
    `unknown`, `state`, `settings`, `hooks`, `overview`. ORM models in `db/models_maintenance.py`,
    router in `api/maintenance.py`, revision `s9_0001` (`0010` since the integration).
24. **No table rebuild on SQLite.** `operations.node_id` becomes nullable and
    `ck_backup_copies_status` is widened by SQLite's documented in-place procedure (edit the
    table's SQL in `sqlite_schema`, bump `schema_version`, `integrity_check`), because a batch
    rebuild drops the old table with foreign keys on and cascades (steps, logs, locks, grants;
    stage 10 tables that reference copies). A migration test on a populated database checks that
    no row is lost. PostgreSQL uses plain `ALTER TABLE`. The ORM keeps `node_id` typed as a UUID
    (`nullable=True` in the column), so agent-side code, which selects its operations by type,
    is unchanged. `parent_id` and its index `ix_operations_parent_id` are added only when
    absent, defined as stage 10 defines them (stage 10's revision must add them conditionally
    too, whichever runs first). The downgrade drops them only when they are present and stage
    10's `restore_id` is not.
25. **One lock, one critical section.** Inside the stage 5 guard: the in-memory checks (grants in
    progress, maintenance, central writers), then the repository row lock and the exclusive
    `resource_locks` row, committed with the operation moving to `running`, then the in-memory
    mark. Marking last means a backup that took its shared row before is seen by the database
    check and a grant is never refused half-way through a backup's start. Released in reverse.
    Backups waiting in the stage 6 queue are woken when the lock goes.
26. **Central writers.** The stage 6 metadata retry runs `restic backup` without an operation
    lock. It now registers as a central writer (`LOCKS.central_writer`): maintenance refuses to
    start while one runs, and the retry waits while maintenance runs. Without this, a restic lock
    seen by maintenance could be the central's own live one.
27. **Orphan adoption.** `backup.orphans.adopt` does not exist: the stage 6 orphan scan was split
    and `BackupService.adopt_orphan(repository_id, snapshot)` is called by the reconcile step
    (cases 3 and 4). The stage 6 scan stores its unknown snapshots in `unknown_snapshots` too, so
    one alert per snapshot holds across restarts; a stored row that a later listing classifies
    as known (or does not list) gets `gone_at`.
28. **Interfaces on the runtime** (integrator wires them): `maintenance_alerts`
    (`MaintenanceAlerts`, stage 7; arguments are a `TargetRef`), `rounds_gate` (`RoundsGate`:
    `busy()`, `wait_idle()`, over stage 8's `runs_in_progress()` / `wait_idle()`), `copies_in_use`
    (`CopiesInUse.open_copies(db, repository_id)`, stage 10), `maintenance_access`
    (`ResticAccess`: tests point it at local repositories). Defaults: log lines, no round, no
    copy in use, stage 5 and stage 11 access. The after-round hook is
    `MaintenanceService.after_round(stack_ids)` (`runtime.maintenance`), to register with
    `schedule.hooks.after_run`.
29. **Events raised** (all through `runtime.maintenance_alerts`): `integrity_check_failed`
    (critical; reasons `check_errors`, `check_aborted`, `repository_missing`,
    `password_mismatch`, `copy_missing`), `integrity_check_passed` (resolves it), `unknown_copy`
    (high, one per snapshot), `unknown_copy_closed` (acknowledge, delete, gone). Catalog targets
    use the same two integrity hooks with a `TargetRef` that has no repository and no stack.
30. **Restic text is never stored.** The first error line of an aborted check goes to the server
    log only; results, audit entries and answers carry outcome, reason code and counts.
31. **Catalog targets** join the weekly check only once stage 11 wrote a catalog copy there
    (`catalog.state`), so a new destination does not raise "repository missing". The stage 11
    copier gained one lock per target (`CatalogCopier.target_lock`), shared with the check.
32. **API additions.** `GET /maintenance/repositories` (every repository and catalog target with
    its maintenance state, for the Destinations page) and `POST /retention/default/preview`
    (the stacks a new default affects, before it is saved). `GET /maintenance` also returns the
    Overview counts. The copies list computes reasons and states from the current plan.
33. **Retention time** is stored the first time a plan sees the copy: the forget step, or a
    preview or copies list whose transaction commits. It is the same value either way.
34. **Passes.** `deferred` counts the jobs deferred at least once (distinct operations). Maintenance operations still
    queued at a restart become `skipped` (`central_restarted`); the window catches them. Purge of
    forgotten copies, passes and maintenance operations after 180 days runs on the runner's
    hourly tick. A changed window sets `maintenance.checked_until` to now.
35. **P14** runs on real repositories with both snapshots written by `backup --stdin --time`;
    the daily after-round forget is not repeated per day (one restic process per day and stack),
    and the unit test `test_daily_application_equals_one_plan` (50 seeded histories) shows that
    daily and weekly application end with the same copies. It takes about 19 minutes and is
    marked `slow`; `addopts` leaves slow tests out by default and
    `./dev py-test-restic -m slow tests/test_retention_p14.py` runs it.
36. **Requests that delete.** The step-up code is spent and committed before the forget is
    queued, so a replayed code queues nothing. A delete by hand of a copy that is not `ok`
    (its metadata still pending) is refused (`copy_meta_pending`, Resolved 8). An unknown
    snapshot deleted by hand becomes `removed` (and its alert closes) only when the fresh
    listing after the forget no longer shows it. The copies list hides only `forgotten` copies
    by default; `missing` and `forget_pending` ones stay visible.
37. **`maintenance.checked_until`** is stored only when a window was found (and on the first
    tick); between those the runner keeps it in memory. The setting is exported with the
    catalog, and a value rewritten every 30 s would make every catalog copy differ.
38. **Window job reasons.** A failed window job carries the reason code of its first failed
    child (`check_errors`, `forget_failed`...); its steps carry no message, the children do.
    A pass's jobs reach the lanes only after its operations are committed.
39. **Web.** No new route: a "Retention" tab on the stack page (rules, preview, apply now, copies
    with reasons and actions), a "Maintenance" section in Settings, and a maintenance section on
    the Destinations page, each a component of its own under `components/maintenance/` mounted with
    one line. Activity names the four types and shows "central" as their node. The mount
    lines in the shared views (stack page, Settings, Destinations, Activity, Operation) are the
    only edits outside `components/maintenance/`, `lib/maintenance.ts` and `api/maintenance.ts`.
40. **Review fixes (12 Dec).**
    - The check's probe reads `cat config` with `--no-lock`: a stale exclusive lock (exit 11,
      verified after a killed prune in `restic/restic:0.20.0`) no longer reads as
      "unreachable"; the check itself clears it (unlock, then one retry).
    - A delete of unknown snapshots forgets only those ids (and our own leftovers), never the
      copies the current plan would forget.
    - A `missing` copy whose data snapshot is listed again is live again (`ok`, or
      `meta_pending` without its metadata snapshot) and never goes through orphan adoption, so
      one wrong or empty listing loses nothing for good. The repository stays "to verify" until
      a check passes (that check resolves the alert and sets it back to ready).
    - The forget step reads the repository's copies with row locks (`SELECT ... FOR UPDATE`,
      PostgreSQL), and pin, unpin and delete by hand read the copy the same way, so a pin
      committed before the plan is seen and one that comes after finds the copy not live (404).
    - SQLite: a backup start holds its write transaction while it waits for the stage 5 guard
      held by maintenance; maintenance's own transaction then times out ("database is
      locked"), which is `busy` (the job is deferred), not a failure. Other database errors
      are not mapped.
    - Pin notes keep 200 characters (cleaned of control characters).
    - A window job waiting for a round no longer blocks a manual check or prune queued after it.
    - The after-round hook reuses a queued plain forget of the same repository.
    - `GET /unknown-snapshots` filters the state in SQL, before the limit.
    - `maintenance_passes.requested_by`: "run now" records the administrator, and the pass's
      operations carry the same value.
    - The tests' `drain` helper lives in the tests, not in the service.

## Verified (restic 0.20.0, `restic/restic:0.20.0`, local repository, 11 Dec)

Drafting checks run by hand. The implementer turns them into scripts under `spikes/stage9/`.

- **M1 forget:**
  - `forget <missing id>` exits 1 with "failed to load snapshot … no such file or directory".
  - `forget <known id> <missing id>` also exits 1, and the known snapshot is **not** removed:
    two snapshots before, two after.
  - Hence Resolved 7.
- **M2 subsets:** with 14 packs, `check --read-data-subset=n/8` for n = 1…8 read groups of
  3, 3, 3, 0, 2, 1, 1 and 1 packs, 14 in total. Each run says "read group #n of k data packs
  (out of total 14 packs in 8 groups)". A group may be empty.
- **M3 check:**
  - `check --json` ends with one line `{"message_type":"summary","num_errors":N,
    "broken_packs":[…],…}`.
  - Exit 0 with no errors.
  - Exit 1 with `num_errors` 1 and the pack id after one byte of a pack was flipped. Only
    subset 2 of 8 found it; the structural check alone and the other 7 subsets passed.
  - A removed pack file is found by the structural check: exit 1, `num_errors` 2.
  - A missing repository exits 10. A wrong password exits 12.
  - Against a REST address with nothing listening, `check` was still retrying after 120 s,
    with no summary.
- **`backup --time`** exists in 0.20.0 ("time of the backup (ex. '2012-11-01 22:08:41')"). The
  P14 test uses it to write snapshots with simulated times.
- Stage 5 D4 (cited, not repeated):
  - While a node backup holds its lock, `prune`, `forget` and `check` exit 11 and `snapshots`
    works.
  - `check` takes an exclusive lock.
  - A killed central command leaves an exclusive lock that `unlock --remove-all` clears.
  - The node-facing rclone works after a central prune.

Tested while building (12 Dec; `spikes/stage9/run.sh` runs `checks.sh` in
`restic/restic:0.20.0` with a read-only root and one throwaway volume named after
`FW_TEST_NAME_PREFIX`; the Python
integration tests repeat the behaviour the code relies on):
- M1 and M2 again: one missing id, alone or with a known id, exits 1 and removes nothing. 32
  packs fell into groups of 4, 3, 3, 3, 3, 6, 2 and 8, 32 in total. `broken_packs` is `null`, not
  `[]`, when empty; a missing repository exits 10 and still prints a summary (the exit code
  decides).
- M4: a `prune` killed with SIGKILL leaves its exclusive lock (the next `prune` exits 11). After
  `unlock --remove-all`, `prune` exits 0 and `check --read-data` passes; the kept copy is intact
  (`test_interrupted_prune_leaves_a_repository_that_checks`).
- M5: 1 GiB on a local disk: backup 8 s, prune under 1 s, `check --read-data-subset=1/8` 1 s,
  `check --read-data` 3 s. 10 GiB was not run; local disks stay far below the limits, remote
  destinations are bound by their bandwidth (about 17 min per full read of 10 GiB at 10 MB/s).
  The limits stay as set.
- M6: with `RESTIC_CACHE_DIR` on a writable volume, `check` (also with a data subset) works with
  a read-only `TMPDIR`; without a writable cache directory every command fails. `backup` and
  `prune` need a writable `TMPDIR` for temporary packs (the central's `/tmp` is a tmpfs).
- M7: a damaged index file and a damaged snapshot file both exit 1 with a `summary` line:
  `check_errors`. `check_aborted` stays for any other ending.
- A `restic backup` killed while holding its lock makes the next `forget` exit 11 on the same
  host; one `unlock --remove-all` and the retry succeed
  (`test_stale_lock_is_removed_and_the_command_retried`).

## Data model (migrations via `./dev py-migration`)

New tables, so stage 5 and 6 tables are not rebuilt on SQLite:

- `retention_policies`: `stack_id` (primary key, references stacks), `keep_last`, `daily`,
  `weekly`, `monthly`, `yearly` (int), `updated_at`, `updated_by`. When a stack has no row, it
  uses the installation default.
- `repository_check_state`: `target` (primary key: `repository:<uuid>` or
  `catalog:<destination uuid>`), `repository_id` (nullable), `destination_id`,
  `check_subset_next` (1–8, default 1), `subsets_done` (int bitmask), `cycle_started_at`,
  `last_full_read_at`, `last_check_at`, `last_check_outcome` (`passed` | `errors` | `not_run`),
  `last_check_detail` (JSON: num_errors, broken_packs ≤ 20, reason code, subset, duration),
  `last_prune_at`, `last_prune_outcome`, `last_prune_detail` (JSON: reason code, duration),
  `last_forget_at`, `unlock_needed` (bool).
  - Stage 5's `repositories.last_check_at` and `last_check_result.check` are written too, so
    the stage 5 API keeps working.
- `unknown_snapshots`: `id` (uuid7), `repository_id`, `snapshot_id` (64 hex), `snapshot_time`,
  `hostname`, `tags` (JSON list), `paths` (JSON list), all cleaned as in Resolved 11.
  Also `first_seen_at`, `last_seen_at`, `acknowledged_at`, `acknowledged_by`, `removed_at`,
  `removed_by`, `gone_at` (absent from a later listing). Unique on (`repository_id`,
  `snapshot_id`).
- `maintenance_passes`: `id`, `trigger` (`window` | `late` | `manual`), `window_at` (planned
  instant, UTC), `created_at`, `started_at`, `finished_at`, `state` (`waiting_for_rounds` |
  `running` | `done` | `incomplete`), `deadline_at`, and the counters `total`, `done`,
  `deferred`, `failed`, `skipped`, `merged_windows`, `requested_by` (`system` or the
  administrator of "run now"). Expires after 180 days, like operations.

Columns added to existing tables (plain additions):

- `backup_copy`:
  - `retention_time` (UTC), `pinned` (bool, default false; stage 6 lists it as "later"),
    `pinned_at`, `pinned_by`, `pin_note` (≤ 200 characters, no secrets).
  - `retention_reasons` (JSON list of `{rule, period}` from the last plan), `retention_at`.
  - `forget_requested_at`, `forgotten_at`, `forget_operation_id`, `warnings` (JSON codes).
  - The `status` values listed in Resolved 5. If a CHECK constraint exists, the migration
    extends it in batch mode.
  - A partial index on (`repository_id`, `retention_time`) for live copies.
- `operations`:
  - `maintenance_pass_id` (nullable). `parent_id` is added by stage 10 and reused here; if
    stage 9 is merged first, it adds the column with the same definition.
  - `node_id` becomes nullable (central-side types). On SQLite this is a batch rebuild of
    `operations`, done once in this migration.
- Settings (typed key/value, stage 2):

  | Key | Default | Notes |
  | --- | --- | --- |
  | `retention.default` | `{keep_last 0, daily 7, weekly 4, monthly 6, yearly 0}` | Installation default; same validation as a policy |
  | `maintenance.window` | `{weekday 6, at "05:00"}` | Monday is 0. Time zone: `general.timezone` |
  | `maintenance.checked_until` | creation time | UTC instant up to which windows were checked (`check_runs` start) |
  | `maintenance.parallel` | 1 | Heavy-lane workers, 1–4 |
  | `maintenance.check_subsets` | 8 | Weeks for a full read. A change resets every cycle |
  | `maintenance.pass_deadline_hours` | 24 | No new repository job starts after it |
  | `maintenance.check_timeout_hours` | 12 | Per repository |
  | `maintenance.prune_timeout_hours` | 6 | Per repository |
  | `maintenance.forget_retry_minutes` | 10 | Quick-lane retry while busy, for up to 6 h |

## Retention: the forget step

`maintenance/forget.py`, `forget_repository(repository_id, *, now, only=None)`. It runs under
the locks (see "Locks"). `only` is a set of copy ids, used for a delete by hand.

1. **Unlock if needed.** When `unlock_needed` is set, run `unlock --remove-all` (audit
   `maintenance.unlock`), then clear the flag.
2. **List.** `snapshots --json` (all hosts, all tags). A failure ends the step: `not_run`
   (`unreachable`, or exit 10 or 12 mapped as in Resolved 13).
3. **Reconcile.** Each listed snapshot is classified in this order:
   1. It is the data or meta id of a live copy → known.
   2. It belongs to a copy in `forget_pending` or `forgotten` → leftover, added to this run's
      forget list.
   3. A `fw-kind=data` snapshot whose `fw-op` names a final backup operation of the catalog,
      with host = that operation's node and `fw-stack` = its stack → handed to the stage 6
      orphan adoption (`backup.orphans.adopt`), which records the copy.
   4. A `fw-kind=meta` snapshot whose `fw-op` names a `meta_pending` copy of the same stack →
      adopted as its meta id (stage 6 rule B4).
   5. Anything else → unknown: upsert into `unknown_snapshots`, and call
      `alerts.unknown_copy(db, repository_id, stack, destination_name, snapshot_id)` (stage 7
      signature) only for a new row that is neither acknowledged nor removed.

   Then:
   - An unknown row absent from the listing gets `gone_at` and its alert is closed (close hook
     **needed from stage 7**, see "Integration points").
   - A live copy whose data id is absent becomes `missing` (Resolved 10).
   - A `forget_pending` copy with both ids absent becomes `forgotten`.
4. **Plan.**
   - Input: the live copies of the repository except `image`, built as
     `CopyRecord(id, retention_time, kind, complete, pinned or in_use, hot=False,
     migration_pending)`.
   - `plan_retention(records, policy, now=now, tz=ZoneInfo(general.timezone))`.
   - The policy is the stack's row or the installation default.
   - `retention_reasons` and `retention_at` are stored on every kept copy, and the forget
     list on the operation result.
   - An in-use copy enters the plan as `pinned=True`. When it is not really pinned, its stored
     reason `pinned` is rewritten to `in_use`.
   - With `only`, the plan is used only to refuse protected copies.
5. **Guards.**
   - The clock guard (Resolved 4).
   - `meta_pending` copies are deferred (Resolved 8).
   - In-use copies are kept by the plan input (Resolved 9).
6. **Forget.**
   - Mark the chosen copies `forget_pending` and commit.
   - Call `forget <ids>` with the ids present in the listing (Resolved 7), at most 100 per
     call.
   - List again, then mark the copies whose ids are all gone as `forgotten`.
7. **Result.** The operation result holds the counts and a safe detail:
   - kept, forgotten, deferred and missing copies, and unknown snapshots;
   - forgotten copy ids;
   - no snapshot paths and no restic text.

   Audit `maintenance.forget` records the repository, stack and counts.

Edge cases:
- **Stack with no copy:** the step lists, reconciles and forgets nothing.
- **Stack deleted** (stage 4 `deleted_at`, or `missing`): its repository is still maintained
  with its policy. Its last copies stay (Resolved decision 2).
- **Stack moved to another node** (stage 10 mode 3): same repository, copies from both hosts,
  one plan.
- **Installation time zone changed:** periods are recomputed at the next run. The settings page
  (stage 12, `PATCH /settings/general`) warns about this before the new zone is saved; the
  stack retention preview shows the effect afterwards, before the next forget.
- **Policy with `keep_last` only:** the period rules are 0, and the never-forget rules still
  apply.
- **Two copies on one day where the later one is incomplete:** the complete one is that day's
  copy. The incomplete one is kept only as the most recent copy, or by `keep_last`.

## Prune

`prune_repository(repository_id)` runs only in a window job or as an administrator's "prune now".

- It is skipped (`skipped` with a reason) on repositories that are to verify or broken
  (Resolved 12), and on a destination that is disabled or `failing`.
- Command: `restic prune` with restic's default `--max-unused 5%` and the central's cache
  directory.
- Stage 6 B6: interrupted copies leave unreferenced packs, and only prune removes them. So
  prune runs every week even when forget removed nothing.
- Timeout `maintenance.prune_timeout_hours`: SIGINT, then SIGKILL after 15 s. The outcome is
  `failed` (`timeout`) and `unlock_needed` is set.
- Exit 11: the stale-lock procedure. Any other non-zero exit is `failed` with a reason code
  and the restic exit code; the last error line is reduced to a safe message (stage 11
  `Restic` runner rules).
- After a pass, the destination's free space is read again (stage 5 `about`).

## Integrity check

`check_target(target, *, read_all=False)`:

1. **Probe.** `cat config --json`, 2-minute timeout (stage 5 exit-code mapping). If it fails,
   the outcome is `not_run`.
2. **Check.** `restic check --json --read-data-subset=<n>/<check_subsets>`, or `--read-data`
   when `read_all`. Timeout `maintenance.check_timeout_hours`; when it fires, the outcome is
   `not_run` (`timeout`) and `unlock_needed` is set.
3. **Classify and record.** Use Resolved 13, record the outcome and update the rotation
   (Resolved 14). Write the stage 5 repository status:
   - `check_failed` on `errors`;
   - `ready` on `passed`, only when the status was `check_failed`;
   - `missing` and `password_mismatch` keep their stage 5 meaning.
4. **Alerts.** On `errors`, call `alerts.integrity_check_failed(db, repository_id, stack,
   destination_name, operation_id)` (stage 7 signature, key `repository:<id>`) with the reason
   code and `num_errors` (parameters **needed from stage 7**). On `passed`, call
   `alerts.integrity_check_passed(db, repository_id)`. A catalog repository has no stack and
   uses the key `catalog:<destination id>`, through a catalog variant of the two hooks
   (**needed from stage 7**).

Backups continue on a repository that is to verify (stage 5 Resolved 19). The repository page
explains what "to verify" means and what to do:
- run "check now — read all data" to see the extent;
- repair outside Ferryway with restic (`repair index`, `repair packs`, `repair snapshots`, as
  the restic documentation's troubleshooting chapter describes; the Ferryway manual links to
  it);
- run "check now" again.

The rotation stays on the failing subset until it passes.

## Maintenance window and passes

`maintenance/window.py`. A single scheduler task of the central, ticking every 30 s.

- **Time.** The window time is `ScheduleTimes.parse(at, [weekday],
  installation_time_zone=general.timezone)`.
  - Daylight-saving rules come from the module: a window that falls in a skipped hour starts
    at the first valid minute; one in a repeated hour starts once.
  - `check_runs(window, last_check, now, running_since)` gives `due` windows, which open a
    pass, and `missed` windows (Resolved 18). `last_check` is the setting
    `maintenance.checked_until`, moved to `now` after each tick; a change of the window sets it
    to `now`, so a new time never fires for an instant before the change.
- **Pass start.** A pass is created in `waiting_for_rounds`. It moves to `running` when no round
  is running (stage 8 `ScheduleService.runs_in_progress()`). It is re-checked on every tick and
  woken by `ScheduleService.wait_idle()`.
  - `deadline_at = started_at + maintenance.pass_deadline_hours`.
  - Only one pass exists at a time. A window that comes while the previous pass still runs is
    recorded as merged into it, and is not started twice.
- **Queue.**
  - Every repository whose destination is enabled, plus every catalog target.
  - Never-checked repositories come first, then those checked longest ago, then by id.
  - Each repository gets one job: forget → prune → check (Resolved 16).
  - A catalog target gets the check only.
- **Fairness with rounds.** Between jobs, the runner starts no new job while a round is
  running. The job already running finishes. Backups of its stack wait in the stage 6 queue:
  the stack has not been stopped yet, so its downtime is not affected. A round's backup waits at
  most the stage 8 queue deadline (`schedule.queue_wait_minutes`, 60 min by default), then ends
  `skipped` (`queue_expired`) with the `backup_failed` alert, and that round sends no success
  ping. A long check (up to 12 h) that started before the round can therefore cost that stack
  one night's copy; the window's default (Sunday 05:00, after the usual night rounds) and the
  rule above keep this rare.
- **Busy repositories.** These are repositories held by a backup or restore, an `unknown`
  operation, or a started restore holding its shared lock (see "Locks").
  - The job is deferred and retried every 10 minutes until `deadline_at`.
  - It ends `skipped` (`busy` or `outcome_unknown`) when the deadline passes.
  - It is never waited on indefinitely.
- **End.** The pass ends `done` when every job is finished, or `incomplete` at the deadline
  with the rest skipped. Skipped repositories sort first in the next pass (oldest
  `last_check_at`).
- **Then.**
  - Call `CatalogCopier.notify_round_finished()` (stage 11), so the catalog reflects forgotten
    copies.
  - Read free space again (stage 5).
  - Audit `maintenance.pass` with the counters.
- **Changing the window** (`PUT /maintenance/window`) recomputes the next time and starts
  nothing. "Run maintenance now" creates a `manual` pass (409 `pass_running` when one runs).
- **Recovery hold** (owner decision of 11 Dec; stage 11 design, Resolved 22). After a restore
  from the catalog, until an administrator confirms that the old central is off:
  - a pass stays `waiting_for_rounds` (forget, prune and its checks all wait: a window job holds
    the repository lock across the three, and nothing touches the repositories before the
    confirmation); windows that come meanwhile merge into it, and it starts at the first tick
    after the confirmation;
  - "Run maintenance now", "Apply now", a prune by hand, a check by hand, deleting a copy and
    deleting an unknown snapshot answer 409 `recovery_hold` (the routes with a step-up code ask
    before spending it); the after-round forget is not queued;
  - any job already queued (forget, prune, check, window, catalog) is deferred (reason
    `recovery_hold`, every retry interval) and ends `skipped` `recovery_hold` at its give-up
    time;
  - checks are suspended too (conservative default; owner question in the stage 11 design):
    `restic check` takes the repository lock and, on a lock it finds, the stale-lock procedure
    runs `unlock --remove-all`, which could remove a live lock of the old central.

## After a round (quick lane)

Stage 8 runs its after-run hooks once for every closed run, in this order: the stage 9 hook,
then stage 11 `CatalogCopier.notify_round_finished()`. The stage 9 hook is
`retention.after_round(stack_ids)`, registered with `schedule.hooks.after_run`, where
`stack_ids` are the stacks of the run that got a copy.

- Stage 9 queues one `forget` for each of those stacks' repositories (any outcome with a copy
  recorded, stage 6).
- It runs them in the quick lane.
- The hook returns when they have finished or been deferred, at most 10 minutes later. So the
  catalog copy that stage 8 triggers next already reflects the forgotten copies.
- A forget deferred as busy is retried every 10 minutes for up to 6 h. The window catches
  anything left.
- Manual backups and pre-restore copies get no immediate forget: the next round of the stack or
  the window applies the rules. "Apply now" on the stack queues one at once.

## Locks

Two layers, both required, taken in this order and released in reverse:

1. **`repositories.maintenance(repository_id)` (stage 5, in memory).**
   - Refused while any operation that was granted the repository is `sent`, `running` or
     `unknown`, whatever its grant (stage 5 point 23).
   - While held, no new grant is created on the repository (`grants.granting` waits or is
     refused).
2. **`resource_lock` (stage 6, database).**
   - One exclusive row (`repository`, id, maintenance operation, `exclusive`), inserted in the
     transaction that moves the operation to `running`.
   - Refused when any row exists for the repository. Backups hold shared rows, and so does a
     stage 10 restore parent for the whole time its children run.
   - While a started restore has released its locks to wait for Portainer (stage 10
     `waiting_portainer`), maintenance may run.
     Its copy is protected as `in_use` (Resolved 9), and prune removes only data that no kept
     snapshot references.

A refused lock means `busy`: the job is deferred, never forced.

**Stale restic locks.** Both layers are held, so no node can hold a grant on the repository,
and any restic lock found is stale.
- On exit 11 the runner runs `unlock --remove-all` (audit `maintenance.unlock`) and retries the
  command once. A second exit 11 fails the step (`locked`).
- This is the specification's rule: remove it only when nothing runs on the repository, then
  retry once.

**The other direction.**
- A backup or restore that finds the exclusive row stays `waiting` in the stage 6 queue (12 h
  expiry for manual backups and restores; a round's backup expires after the stage 8 queue
  deadline, see "Fairness with rounds"). Stage 6 already chooses only operations whose locks
  are free.
- Stage 5 refuses data requests without a grant, so nodes cannot reach the repository while
  maintenance runs (P8 and P9 keep holding).

**Central restart.**
- At startup, maintenance operations still `running` become `failed` (`interrupted`), not
  `unknown`: the central knows its child process ended. This covers parents, children and
  single operations; the children of a parent that has not run yet become `skipped`.
- Their `resource_lock` rows are removed and `unlock_needed` is set on their repositories.
- Stage 6's startup rule (`sent`/`running` → `unknown`) must skip operations with a null
  `node_id`.
- `forget_pending` copies are completed by the next forget step.

## API (`/api/v1`; observers read, admins write)

| Method and path | Notes |
| --- | --- |
| `GET /stacks/{id}/retention` | `{policy, source: "stack" \| "default"}` |
| `PUT /stacks/{id}/retention` | admin. Body: `{keep_last, daily, weekly, monthly, yearly}`, or `{use_default: true}`. 422 `retention_invalid` (each count 0–1000, at least one above 0). Needs `name` (the typed stack name) when the preview forgets a copy that the current policy keeps (422 `typed_name_required`) |
| `POST /stacks/{id}/retention/preview` | admin. `{policy}` → `{keep: [{copy_id, reasons}], forget: [copy_id], deferred: [{copy_id, reason}]}`. Computed from the catalog with the same function, no restic |
| `POST /stacks/{id}/retention/apply` | admin. Queues a quick-lane forget: 202 `{operation_id}` |
| `GET /retention/default`, `PUT /retention/default` | `PUT` is admin. The answer lists the stacks that use it, with how many copies the next forget would remove from each |
| `GET /stacks/{id}/copies?include_forgotten=` | Stage 6 list plus `pinned`, `pin_note`, `retention_reasons`, `retention_state` (`kept` \| `to_forget` \| `deferred` \| `in_use`), `status`, `warnings`, and `keep_until` for pre-restore copies |
| `POST /copies/{id}/pin`, `POST /copies/{id}/unpin` | admin. `{note}` on pin; audited |
| `DELETE /copies/{id}` | admin, step-up, `name` = typed stack name. 409 `copy_pinned`, `copy_protected`, `copy_in_use`; 202 `{operation_id}` |
| `GET /repositories/{id}/maintenance` | Rotation and last outcomes of forget, prune and check, `to_verify` |
| `POST /repositories/{id}/check` | admin. `{read_all: bool}`; heavy lane; 202 |
| `POST /repositories/{id}/prune` | admin; heavy lane; 202. Allowed on a repository to verify only with `{force: true}` and the typed stack name |
| `GET /unknown-snapshots?repository_id=&state=open\|acknowledged\|removed\|gone` | Cleaned fields only |
| `POST /unknown-snapshots/{id}/acknowledge` | admin; resolves its alert |
| `DELETE /unknown-snapshots/{id}` | admin, step-up, `name` = typed stack name; quick-lane forget of that single id; resolves its alert |
| `GET /maintenance` | Window (`weekday`, `at`, `time_zone`), `next_window_at`, current pass, last 20 passes |
| `PUT /maintenance/window` | admin. `{weekday 0–6, at "HH:MM"}` |
| `POST /maintenance/run` | admin. 202 `{pass_id}`; 409 `pass_running` |

Maintenance operations appear in `GET /operations`, with types `maintenance`, `forget`, `prune` and `check`,
`node_id` null, and their steps and log lines. Log lines are the runner's own messages and safe
restic summaries only. They never contain restic stderr text, paths inside snapshots or
environment values.

## Web UI (en + it)

- **Stack page, "Retention" tab:**
  - Policy form: five counts, with "use installation default" and the current default shown.
  - Live preview: how many copies stay and how many go; the list of copies that would go.
  - Typed stack name when the preview removes copies kept today.
  - "Apply now".
  - Text: "7 daily = the 7 most recent days that have a copy".
- **Stack page, copies list:** each copy shows badges, as text and icon:
  - why it is kept ("daily 2026-12-10", "monthly 2026-11", "pinned", "kept before a restore
    until …", "most recent", "last successful", "last copy with data");
  - "will be removed at the next cleanup";
  - "incomplete", "metadata pending", "missing from the repository".

  Actions: pin with a note, unpin, delete (typed name and step-up). The toggle "show removed
  copies" shows the 180-day history.
- **Destinations page, repositories tab:**
  - status, with "to verify" as text and icon;
  - last check (date, outcome, subset n/8), "data fully re-read on …" or "full read in
    progress: k of 8";
  - last prune (date, outcome), last cleanup;
  - the number of unknown copies, with their list: time, host and tags as plain text, with
    acknowledge and delete.

  Admin actions: "check now", "check now — read all data", "prune now". A repository to verify
  shows the explanation from "Integrity check".
- **Settings → Maintenance:**
  - window day and time with the installation time zone and the next window;
  - the installation default retention (a dialog lists the affected stacks and counts);
  - the history of passes (trigger, start, end, done, deferred, skipped, failed);
  - "run maintenance now".
- **Activity:** filter values `maintenance`, `forget`, `prune`, `check`. Node shown as "central".
- **Overview:** a "maintenance" card counting repositories to verify, repositories not checked
  for 14 days, failed prunes and open unknown copies.

## Integration points

- **Stage 5:** uses the restic runner, environment and exit codes, `repositories.maintenance`,
  grants and the repository `status`. New: the destinations page shows the stage 9 maintenance
  fields. Stage 5 Resolved 19 (grants allowed on `check_failed`) is relied on.
- **Stage 6:**
  - Its `resource_lock` is reused with an exclusive mode.
  - The dispatcher ignores rows with a null `node_id`, and so does the startup rule.
  - New `backup_copy` columns and states. The parent choice and the copies list use live
    copies only.
  - `retention_time` is set when a copy is recorded.
  - Orphan adoption is called by the reconcile step. The in-memory "unknown copy" set is
    replaced by `unknown_snapshots`.
  - The `meta_pending` retry skips copies that are not live.
- **Stage 7:** hooks `integrity_check_failed` / `integrity_check_passed` (critical, lasting,
  key `repository:<id>`) and `unknown_copy` (key per snapshot). No new event. **Needed from
  stage 7:**
  - optional `reason` (fixed code) and `num_errors` parameters on `integrity_check_failed`;
  - a catalog-target variant of `integrity_check_failed` / `integrity_check_passed` (no stack,
    key `catalog:<destination id>`);
  - a close hook for `unknown_copy` (`unknown_copy_closed(db, repository_id, snapshot_id)`):
    stage 7 closes that alert only by an administrator's hand today, and stage 9 closes it on
    acknowledge, delete and when the snapshot is gone.
- **Stage 8 (as its design states):**
  - After-run hooks in this order: `retention.after_round(stack_ids)` (stage 9, registered with
    `schedule.hooks.after_run`), then `CatalogCopier.notify_round_finished()` (stage 11).
  - `ScheduleService.runs_in_progress()` and `wait_idle()` for the window.
  - Copies written by rounds have kind `scheduled`.
  - A round's backup that finds the exclusive repository lock waits in the queue, bounded by
    stage 8's per-run queue deadline.
- **Stage 10:**
  - Writes `pre_restore` copies (kept 14 days; `restore_id` set).
  - Its parent operation holds the shared repository lock while its children run.
  - Needed from stage 10: `restores.open_copies(db, repository_id)`, the copies of restores
    that have started and are not final. Maintenance treats these copies as in use.
  - The copy pickers list live copies only. A copy forgotten after a draft plan was made gives
    `copy_gone` at start (stage 10 rule).
- **Stage 11:**
  - The comparison's expected snapshots are the live copies.
  - The weekly check includes the catalog targets and shares a per-target lock with the
    copier.
  - The `maintenance.*` audit prefix is already excluded from its configuration-change trigger.
  - The recovery hold (`Runtime.recovery_hold`, stage 11 Resolved 22) suspends forget and prune;
    see "Maintenance window and passes".

## Tests

- **Python unit** (SQLite and PostgreSQL):
  - Mapping of catalog rows to `CopyRecord`: kinds, image excluded, `meta_pending` deferred,
    missing excluded, in-use kept.
  - `retention_time` clamping and `copy_time_mismatch`; the clock guard.
  - Reconcile classification for each of the five cases, with a listing fixture (JSON from
    restic 0.20.0), including forged tags and control characters in the hostname.
  - The forget state machine with a fake restic program: a crash after `forget_pending`, a
    failed call with partly removed ids, and a known id with a missing id (the M1 behaviour
    replayed by the fake).
  - Check classification for each row of Resolved 13 and rotation bit arithmetic, including
    a change of `check_subsets`.
  - Window times with `ScheduleTimes` (Europe/Rome, a 02:30 window on both daylight-saving
    Sundays), missed-window catch-up (newest missed window older than 6 days → none), passes
    waiting for rounds, deadline, deferral and merged windows, with a fake clock.
  - Lock refusals: shared lock held (backup, restore parent), grant in progress, `unknown`
    operation; a copy of a started restore kept as `in_use`.
  - Startup recovery of interrupted maintenance.
  - API roles, step-up and typed names, validation, preview equal to the applied plan.
  - Leak test (P17): planted repository password and definition text never appear in
    operation logs, alerts, audit or answers.
  - The incremental and one-shot equivalence: for 50 seeded random histories (gaps, several
    copies a day, incomplete copies, pins, pre-restore copies), applying the plan day by day
    and dropping the forgotten copies ends with the same set as one plan at the end.
- **Integration with real restic** (`./dev py-test-restic`, `test_maintenance_restic.py`, local
  destination, throwaway names from `FW_TEST_NAME_PREFIX`):
  - forget by ids; a leftover after an interrupted forget;
  - prune after forget (raw data size shrinks);
  - the subset rotation over 8 runs covers every pack (the sum of "read group #n of k" equals
    `list packs`);
  - a flipped byte in one pack: 8 rotating checks find it in exactly one subset, and "read all
    data" finds it at once → `check_failed`, alert open, and a write grant is still created;
    with the byte restored, a check passes → `ready`, alert resolved;
  - a removed pack is found by the structural part;
  - a stale exclusive lock (central command killed) → unlock and one retry;
  - M4 as a test.
- **P14 (closes the acceptance test)**, in the same integration suite, `test_retention_p14.py`:
  - **Setup:** time zone Europe/Rome, default policy, simulated clock.
    - Each day, one round at 02:30 local writes a real data snapshot and a meta snapshot with
      `restic backup --time` (tiny different files, host = a node UUID, stage 6 tags) and
      records operation and copy rows.
    - Every Sunday at 05:00, and once at the final `now`, a real pass runs the real forget
      step, prune and check.
    - The daily `retention.after_round` forget runs against the catalog only (fake restic
      program), so the test does not start a restic process per day for it. The unit
      equivalence test covers daily against weekly application.
  - **Range:** 2026-04-01 to 2026-11-29. The final `now` is 2026-11-29 12:00. The period
    crosses the end of daylight-saving time (25 Oct, 02:30 happens twice and runs once).
  - **Stack A, baseline:** 243 daily copies. Expected live copies at the end (written in the
    test, computed by hand and cross-checked with the module): 2026-11-29, 11-28, 11-27,
    11-26, 11-25, 11-24, 11-23 (daily), 11-22, 11-15, 11-08 (weekly), 10-31, 09-30, 08-31,
    07-31, 06-30 (monthly). That is 15 copies, and 228 copies forgotten.
  - **Stack B, extended:** the same days except 11-24 and 11-25 (node unreachable). Plus:
    - a manual copy on 11-27 at 18:00 and a complete manual copy on 11-29 at 01:15;
    - the 11-29 02:30 copy incomplete;
    - the 04-15 copy pinned;
    - pre-restore copies on 11-20 and 11-10 at 10:00;
    - one unknown data snapshot dated 2026-05-05 (unknown `fw-op`).

    Expected live copies: 11-29 02:30 (most recent, incomplete), 11-29 01:15 (daily, weekly
    W48, monthly 2026-11, last successful), 11-28, the 11-27 manual copy, 11-26, 11-23, 11-22
    (daily and W47), 11-21, the 11-20 pre-restore copy, 11-15, 11-08, 10-31, 09-30, 08-31,
    07-31, 06-30, and 04-15 (pinned). That is 17 copies. 228 copies are forgotten, among them
    the 11-10 pre-restore copy and the 11-27 02:30 copy.
  - **Asserted at the end:**
    - the live catalog copies equal these lists;
    - `restic snapshots` holds exactly their data and meta ids plus the unknown snapshot;
    - the unknown snapshot has one open `unknown_copy` alert and was never forgotten;
    - `check --read-data` passes;
    - every pass ended `done`.
  - Runtime: about 1,000 restic backup processes plus 36 passes. It is marked slow, and its
    duration is measured when it is implemented. If it is too slow, the meta snapshots use
    `backup --stdin` (no file tree), and only stack B keeps real meta snapshots.
- **Web (Vitest):** the retention form and preview (typed name only when something kept would
  go), copy badges, pin and delete dialogs, the repositories tab with "to verify", the
  maintenance settings, every key present in both languages.
- **E2E** (`./dev e2e`: central, Caddy, rclone, one agent, the stage 6 fixture stack, local
  destination):
  1. Three "back up now" runs.
  2. Policy `keep_last 1`, other counts 0. The preview shows 2 copies to remove and asks for
     the typed name. "Apply now" → the destination's repository holds 1 data and 1 meta
     snapshot.
  3. A snapshot written into the repository by the test with an unknown `fw-op` → the
     `unknown_copy` alert is visible, the copy is not removed by the next forget, then it is
     acknowledged.
  4. "Run maintenance now" → forget, prune and check pass; the repository is `ready` with
     subset 1 done.
  5. One byte flipped in a pack file, then "check now — read all data" → "to verify" and a
     critical alert in the UI. A new backup still succeeds.
  6. The byte restored, "check now" → `ready`, alert resolved.
  7. A backup requested while a check holds the lock waits (`waiting`), then succeeds.

  Acceptance tests closed: **P14**. Re-run: P8 and P9 (no node access during maintenance) and
  P17 (maintenance logs).

## Timeouts and limits

| What | Value | Where |
| --- | --- | --- |
| Pre-restore copies kept | 14 × 24 h from the snapshot time | `retention.policy` |
| Probe before a check | 2 min | central |
| Check | 12 h per repository (setting) | central |
| Prune | 6 h per repository (setting) | central |
| restic stop | SIGINT, 15 s, SIGKILL | central |
| Forget ids per call | 100 | central |
| Busy retry | every 10 min; quick lane up to 6 h, heavy lane until the pass deadline | central |
| Pass deadline | 24 h after the pass starts (setting) | central |
| Late pass after a missed window | 10 min after startup, if missed less than 6 days ago | central |
| Catalog copy after a round's forget | at most 10 min after the round's end | central |
| Clock guard | `now` ≥ newest `retention_time` − 10 min | central |
| `retention_time` check | snapshot time within the operation's window ± 1 h | central |
| Forgotten copy rows | 180 days | hourly purge |
| Maintenance passes | 180 days | hourly purge |

## Integration (13 Dec)

Stage 9 was built on the wave B base and replayed onto `main` after stages 7 and 8 and the web
UI track. Decisions taken there:

1. **Migration:** `s9_0001` became `0010` (down revision `0009`, file
   `0010_retention_maintenance.py`); the Alembic line is 0001–0010. The SQLite in-place edit of
   `operations.node_id` and `ck_backup_copies_status` is unchanged and still matches the table
   text after 0007–0009 (the migration test now populates at 0009). `operations.parent_id` and
   `ix_operations_parent_id` are added only when absent and dropped only when present and
   stage 10's `restore_id` is absent. Stage 10's revision `0011` adds them only when absent and
   never drops them (stage 10 design, "Integration (13 Dec)" item 1).
2. **Alerts:** `notify/maintenance_hooks.py` (`AlertMaintenanceHooks`, set as
   `Runtime.maintenance_alerts` by the application), each alert in a savepoint as for the
   rounds. Stage 7 gained:
   - `reason` (filtered to a code, otherwise `other`) and `num_errors` on
     `integrity_check_failed`; explanations under `alerts.checkReasons` (en, it), exported to
     the channel catalog as `reasons.check`;
   - the catalog variant `catalog_check_failed` / `catalog_check_passed`: same event, key
     `catalog:<destination id>`, no stack, parameter `variant: "catalog"`. The web page and the
     channel messages then use the event's `titleCatalog` / `resolvedCatalog` texts;
   - `unknown_copy_closed(db, repository_id, snapshot)`: closes the alert as resolved
     (`closed_by` system). Stage 7's "closed by an administrator = acknowledged" rule is
     unchanged; stage 9 keeps its own acknowledged state in `unknown_snapshots`.
   - A failed write of `unknown_copy` is logged and not retried: the snapshot is already stored,
     so it stays visible on the repository (open unknown copies) without an alert.
3. **One alert per unknown snapshot:** stage 6's orphan scan and stage 9's reconcile both store
   the snapshot with `unknown.record` and raise only when the row is new, and both build the
   key from the stored id (an odd id longer than 64 characters is cut the same way for raise
   and close). Tested both orders (`test_maintenance_alerts.py`).
4. **Rounds:** `runtime.rounds_gate = runtime.schedules`. Stage 8's `wait_idle(timeout)`
   returns nothing and raises `TimeoutError`; stage 9 only calls `busy()`, and the protocol now
   has stage 8's signature. `busy()` reads the database in its own session, so the pass
   advance asks it before opening its session (on SQLite the nested write transaction waited
   for the busy timeout and failed "run maintenance now").
   `MaintenanceService.after_round` is registered with
   `schedule.hooks.after_run(schedule.hooks.for_stacks(...))` before the startup (which runs the
   hooks of runs closed before a restart) and before the catalog hook, and removed at shutdown.
   A replayed hook only queues its forgets: the lanes start later in the lifespan.
5. **Health:** the maintenance lanes and ticker are among the tasks the health check watches.
   Shutdown: rounds first (their hooks may finish within 30 s), then the other services, then
   maintenance.
6. **One repository lock.** Every place where the central touches a repository takes the
   same two layers, `destinations.locks.LOCKS` (in memory: guard, maintenance mark, central
   writers) and the `resource_locks` rows:
   - backups, manual and of rounds (stage 8 goes through stage 6): a shared row, and a grant,
     which is refused while the repository is marked;
   - the metadata write and retry of stage 6: `LOCKS.central_writer`, refused while marked;
   - stage 6's stale-lock `unlock --remove-all`: the exclusive row, then the mark, refused
     while a central writer runs (it kept the row only before);
   - stage 9 maintenance: `maintenance.locks.hold` (both layers, see "Locks");
   - stage 5's `repositories.maintenance()` (used only by tests now): the mark, refused while a
     grant is held or a central writer runs;
   - stage 6's orphan scan and stage 9's listing read with `--no-lock`.
   Catalog repositories have no repository row: the copier and the catalog check share the
   per-target lock `CatalogCopier.target_lock`.
7. **Stage 10:** `Runtime.copies_in_use` keeps its default (no copy in use) until stage 10's
   central side is merged; its `restores.open_copies` returns a list, so the adapter wraps it in
   a set.
8. **Web:** the Retention tab of the stack page, the Maintenance section of Settings and the
   repository maintenance on Destinations use the theme tokens instead of fixed colours.
9. **SQLite connection open:** the engine opens SQLite connections shielded from cancellation
   (`db/engine.py`). A service cancelled at shutdown while `aiosqlite` opened a connection left
   that connection unclosed; its `ResourceWarning` failed the full SQLite suite at random
   since stage 9 (the open was traced to a cancelled Portainer sync task).

## Open questions (technical)

1. M4–M7 were run (see "Verified"); M5 only at 1 GiB. The timeouts above stay first values for
   remote destinations.
2. Whether `prune --json` gives a usable summary in 0.20.0 (freed bytes) is not checked. Until
   it is, only outcome, duration and the destination's free space are shown.
3. A destination that drops in the middle of a check may give `errors` instead of `not_run`
   (Resolved 13). This is accepted as the safe side. How often it happens on SMB, FTP and S3 is
   not measured.
4. Checked against the stage 8 and stage 10 central designs: `retention.after_round`,
   `schedule.hooks.after_run`, `ScheduleService.runs_in_progress()` / `wait_idle()` (stage 8)
   and `restores.open_copies(db, repository_id)` (stage 10 integration points) match. Stage 8
   runs its after-run hooks in a background task, off its scheduler tick, because
   `retention.after_round` can block for up to 10 minutes.
5. The Overview "maintenance" card is the `maintenance` field of stage 12's `GET /overview`:
   `{to_verify, not_checked_14d, prune_failed, unknown_copies}`. Stage 12 builds the Overview
   page; this stage only provides the counts (`maintenance.overview_counts(db)`).
