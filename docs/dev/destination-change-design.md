# Destination change of a stack with copies

Owner decision of 11 Dec (specification, decision log): the destination of a stack that already
has backups may change. At each change the administrator chooses:

- **move** the old copies to the new destination: copied with restic, verified, then removed
  from the old destination;
- **keep** them on the old destination, where they stay listed and restorable.

A second decision of the same day keeps a destination with linked stacks from being deleted;
this design extends that rule to copies left on it (see Delete rule). A decision of 15 Dec adds
a way to delete by hand the copies a "keep" left on an old destination (see Deleting the copies
left on an old destination).

Before this change, `PUT /stacks/{id}/destination` refused any change while the stack had a
repository on its current destination (stage 5 point 7, 409 `stack_has_repository`).

## Scope

- Central: `ferryway_central/moves/service.py` (operation type `destination.change`), the
  two-repository restic command (`maintenance/restic.py`, `pair_command`), API changes in
  `api/destinations.py`, `api/operations.py` and `api/backups.py`, startup wiring in `app.py`.
  Deleting the copies left on an old destination: `api/maintenance.py` and the stage 9 forget
  (`maintenance/forget.py`, `maintenance/service.py`).
- Web: the choice in the stack's Destination section, the operation in Activity, en and it
  texts.
- No agent change. Nodes never take part: both repositories are reached by the central only.
- No migration. The operation keeps its state in `operations.params` / `result` and in
  `operation_steps`; the leftover rows use existing `backup_copies` columns.

## Paths

### Keep (`PUT /stacks/{id}/destination` with `keep_copies: true`)

- The stack's link (`stack_destinations`) moves to the new destination in one transaction.
- The copies keep their repository, hence their destination. They stay in the copies list
  (with their destination name), are kept or forgotten by retention on that repository
  (stage 9 handles every repository, not only the stack's current one) and restore from there
  (stage 10 uses the copy's own repository; the API test plans a restore of a kept copy and
  checks its repository). An in-place restore of a kept copy makes its safety copy in the
  stack's current repository: the restore takes a SHARED lock on it next to the copy's own
  (stage 10 point 68), which also keeps a move from the current destination from starting
  during the restore.
- Recorded as a `destination.change` operation that is final at once (`succeeded`, one step
  `switch`, message `copies_kept:<n>`), so the change shows in Activity and in the audit log
  (`stack.destination`, detail `copies: kept`).
- "Apply retention now" (`POST /stacks/{id}/retention/apply`) starts one forget per repository
  of the stack that holds live copies, the current destination's first (`operation_id`; all of
  them in `operation_ids`). A repository that refuses (busy) is skipped and named in the audit
  detail; its copies wait for the next maintenance window. Before, the endpoint picked one
  repository, which with copies on two destinations could be either.
- No step-up code: nothing is deleted, as for the first choice of a destination.
- `GET /stacks/{id}/destination` lists, in `kept_elsewhere`, every other destination holding
  live or `missing` copies of the stack (`{destination_id, destination_name, copies,
  missing}`).
- No repository lock: a backup past its preparation finishes in the old repository (its copy
  stays there, like the others); a queued backup binds its repository when it starts, so it goes
  to the new destination. A backup bound to the old repository whose preparation has not yet
  checked it fails with `destination_changed` ("start the backup again"); nothing was stopped.
  The other users of an existing copy (stage 6 metadata rewrite, stage 9, stage 10) use the
  copy's own repository and are not affected.
- A plain `PUT` (no live copy on the current destination, so no choice) is refused with 409
  `backup_in_progress` while a backup of the stack bound to the current repository has not
  finished or has an unknown outcome: its copy would land on the old destination after the
  change with no choice made for it. With `keep_copies` that copy simply joins the kept ones.
- Any `PUT` (with or without `keep_copies`) is refused with 409 `restore_in_progress` while a
  restore operation of the stack is open or has an unknown outcome: an in-place restore waiting
  for its safety copy would otherwise fail `destination_changed`. A move is already refused
  through the repository lock (`copy_in_use`, `repository_busy`).

### Move (`POST /stacks/{id}/destination/move`)

Admin role, step-up code (`X-Ferryway-Totp`) and the stack name typed again (it deletes the old
copies). The code is spent once both repository locks are taken, in a transaction of its own: a
refusal before that (busy, outcome unknown) leaves it unspent. Answer `202` with the
operation id; the web page opens the operation.

Refused (409 unless noted) when:

| Code | Condition |
| --- | --- |
| `name_mismatch` (422) | typed name differs |
| `same_destination` | the stack already uses it (or has no destination yet) |
| `destination_disabled`, `role_not_supported` | the new destination |
| `source_disabled` | the current destination is disabled |
| `no_copies` | no live copy on the current destination (use `PUT`) |
| `source_not_ready` | old repository never initialised, missing, wrong password, unreachable |
| `target_not_ready` | the new repository exists, is initialised and not `ready` |
| `destination_change_running` | another change of this stack is open |
| `rounds_running` | a backup round runs (stage 8 `busy()`) |
| `copy_in_use` | a started restore uses one of the copies (stage 10 `open_copies`) |
| `backup_in_progress` | a backup of the stack already bound to the old repository is still `pending` (sent, running and unknown ones hold the locks): a definition-only copy is written by the central while its operation stays `pending`, so after a restart its snapshot may be in the old repository with no copy row yet, and the plan would leave it behind |
| `repository_busy`, `outcome_unknown` | either repository lock is not free (see Locks) |
| `recovery_hold` | the central was rebuilt from the catalog and the hold is set (see Recovery hold) |
| `destination_removed` | the new destination was deleted after the checks and before the operation existed (a delete is refused once it exists); nothing is left behind |

A request refused once its operation exists (`repository_busy`, `outcome_unknown`,
`destination_removed`, a rejected step-up code) withdraws its lock rows, steps and operation,
and deletes the target repository row if this request created it and nothing uses it (never
initialised, no copy, no lock row, no operation, no other open change of the stack): an empty
row would block edits of the destination's folder (`destination_has_repositories`).

`PUT` without `keep_copies` on a stack with live copies on its current destination answers 409
`stack_has_copies`: the choice is never implicit. A stack whose current repository holds no live
copy changes destination with a plain `PUT`, as before stage 5 point 7 existed.

## The move operation

Type `destination.change`, `node_id` null (shown as "central"), `stack_id`, `repository_id` =
the old repository, params `{mode, from_destination_id, to_destination_id,
source_repository_id, target_repository_id}`; later `copies` (the plan) and `keys` (see
below). Five steps:

1. **prepare**
   - Opens the new repository (`cat config`). When its row was never initialised and restic
     reports exit 10, it is created with `init --copy-chunker-params` from the old repository,
     so data copied now and data backed up later share chunk boundaries (restic docs, "Copying
     snapshots between repositories"; the parameters cannot change later). `restic_id`,
     chunker polynomial and version are stored as `ensure_repository` does.
   - Refuses a stored id that differs (`target_mismatch`), a missing initialised repository
     (`target_missing`), a wrong password, an unreachable destination.
   - Writes the plan into the operation once: every live copy (`ok`, `meta_pending`) of the old
     repository with its data and metadata snapshot ids. Both locks are held, so no copy is
     added or removed meanwhile.
2. **copy**
   - Lists the old repository; a planned snapshot that is gone fails
     (`source_snapshot_missing`, run an integrity check).
   - Stores each planned snapshot's key (its `original`, or its id) in `params.keys`, for the
     undo.
   - `restic copy <ids>` in batches of 50 on the two-repository command.
3. **verify**
   - Lists the new repository and maps each planned snapshot to exactly one new snapshot with
     the same key, tree and time (`mapping_incomplete` otherwise; two candidates count as
     none).
   - `restic check --json --read-data <new ids>`: the whole structure plus every pack used by
     the copied snapshots. Not `passed` fails (`verify_failed`); a real check error marks the
     new repository `check_failed` ("to verify").
4. **switch**: one transaction (details under Catalog).
5. **cleanup**
   - Stage 9's forget step on the old repository with nothing chosen by retention
     (`forget_repository(only=set())`): it reconciles, forgets exactly the leftover ids, lists
     again and marks them `forgotten`.
   - Then stage 9's prune. A prune that is skipped or fails leaves the space to the next
     maintenance (warning, step `done`, message `old_copies_forgotten`).
   - A forget that cannot run (old destination down, clock guard) leaves the leftovers
     `forget_pending`; stage 9 forgets them at its next run on that repository (rule 2 of its
     reconcile). The operation still succeeds, with a warning and the step `failed`
     (`old_copies_left`).

Step messages are codes (`copies_to_move:<n>`, `snapshots_copied:<n>`,
`snapshots_verified:<n>`, `copies_moved:<n>`, `copies_kept:<n>`, `old_copies_removed`,
`old_copies_forgotten`, `old_copies_left`), translated by the web. Failure reasons:
`source_missing`, `source_password_mismatch`, `source_unreachable`, `source_snapshot_missing`,
`target_missing`, `target_password_mismatch`, `target_unreachable`, `target_mismatch`,
`target_init_failed`, `copy_failed`, `copy_timeout`, `mapping_incomplete`, `verify_failed`,
`snapshot_conflict`, `link_changed`, `recovery_hold`, `internal_error`, `interrupted`. A
repository the central cannot open at all mid-move (its destination disabled or removed, its
rclone process down) gives `source_unreachable` or `target_unreachable`; for the two-repository
command the side is the one that does not open alone. `interrupted` here means the central
stopped before the request took both locks (the web has its own text for a move). Log lines are the central's own text
(counts, never restic output); restic errors pass `safe_line` with both repositories' secrets
hidden.

Timeouts: copy and verify 24 h per command, prune stage 5's 6 h, listings and forget stage 9's
values.

## Catalog (the switch transaction)

1. `UPDATE operations SET detail='switch' WHERE id=… AND cancel_requested_at IS NULL AND
   status='running'`; no row means a cancel won: stop.
2. Rows of the new repository that already name a copied snapshot:
   - `forget_pending` or `forgotten`: leftovers of an earlier move away from this repository
     that were not forgotten yet (restic copy then found the snapshot there and skipped it).
     They are deleted: the moved copy owns the snapshot now.
   - any other state: `snapshot_conflict`, nothing changes.
   - Unknown-snapshot rows with those ids (an earlier undo that could not run) are deleted and
     their alert closed.
3. Each planned copy that is still live in the old repository with its planned data id is
   **rewritten in place**: new repository, new data and metadata ids. The copy id stays, so
   pins, retention state, restore links and the backup operation link keep working. A metadata
   snapshot written after the plan was not copied: the copy goes back to `meta_pending` and
   stage 6 writes it again in the new repository.
4. For each moved copy a **leftover row** on the old repository keeps the old ids: state
   `forget_pending`, warning `moved`, `forget_operation_id` = this operation, no operation link
   (the unique `operation_id` stays with the copy). These are "catalog rows of old copies that
   keep their destination": the old destination's history shows them `forgotten` for 180 days.
   The default copies list hides them (the copy is listed once, on its new destination).
   A definition-only copy (owner decision of 11 Dec: its data snapshot is empty) moves like any
   other: the flag stays on the rewritten copy and is copied to its leftover row.
5. Restore plans not started yet (`draft`, `checking`, `ready`) of a moved copy take its new
   repository and snapshot ids. A restore cannot start while the change is open
   (`POST /restores/{id}/start` answers 409 `destination_change_running`), and `copy_in_use`
   with the shared repository row refuses a move while one runs. A start that raced the
   request (its parent still waiting for its locks) is caught by the restore's recheck: the
   copy's repository or snapshot ids differ from the plan's, so it fails `preflight_stale`
   before anything is stopped.
6. The stack's link (read `FOR UPDATE` on PostgreSQL, as the `PUT` does) must still name the
   old destination: a `PUT` that raced the request and changed it meanwhile fails the switch
   with `link_changed` (rolled back, then the undo of a failure before the switch). Otherwise
   it moves to the new destination; the step `switch` becomes `done`; audit
   `stack.destination.moved`.

Why in place and not new rows: stage 6's orphan adoption and stage 9's reconcile recognise a
snapshot by the copy rows of its repository and by the `fw-op` tag. With the copy rewritten and
the old ids kept as leftovers, every snapshot on both sides is known at every moment after the
switch: no "unknown copy" alert, no second copy for one backup operation.

## Locks

The unified repository lock of stage 9 (two layers), on both repositories, taken in a fixed
order (sorted ids), all or none, from the request to the end of the operation:

- in memory (`destinations.locks.LOCKS`): refused while marked (maintenance) or while a central
  writer runs; then marked, so no grant is created and no central writer starts;
- database: under `SELECT … FOR UPDATE` of the repository row, refused while a grant is in
  force, while another operation holds a row on the repository, or while an operation on it is
  in flight or "outcome unknown" (`maintenance.locks.repository_problem`, stage 9's own check);
  then one exclusive `resource_locks` row per repository.

So the move is refused while a backup (manual or of a round), a restore (its parent's shared
row, its children's grants) or maintenance holds either repository, and while it runs those
wait: backups in the stage 6 queue, maintenance deferred (`busy`), a restore parent at its 2 s
sweep. A refusal at the request removes the operation it had just created; any other error
while taking the locks (a lost database connection, a lock timeout) also gives back what was
taken and removes the operation, so no repository stays held without a runner. The final state
of the operation and the removal of its lock rows are one transaction, so a stop between them
cannot leave both repositories held by a finished operation.

## Cancel

`POST /operations/{id}/cancel` (admin) for this type:

- **Before the switch**: `cancel_requested_at` is set (same row update as the switch, so one
  of them wins) and the running step is stopped (the restic child gets SIGKILL with its process
  group, `maintenance.restic.run`). The undo then forgets, on the new repository, the snapshots
  whose key belongs to the plan and that no catalog row knows (what this attempt copied); their
  packs go at the next prune. The operation ends `cancelled`, the locks are released, the old
  side never changed. A failure before the switch does the same and ends `failed`.
- **After the switch**: refused, 409 `too_late`. Only the removal of the old snapshots is left.
- `can_cancel` on the operation page follows these rules.

A killed restic leaves stale locks (restic 0.20.0, checked: a `copy` killed mid-way leaves a
non-exclusive lock on both repositories). The next exclusive command on that repository (check,
forget, prune) meets exit 11; `run_with_unlock` removes the locks and retries once, which is
safe because both layers are held.

## Central restart

- `DestinationChangeService.recover()` runs in the startup sequence right after stage 9's
  recover and before any service that reaches a repository starts. An open operation keeps its
  two `resource_locks` rows (stage 9's recover touches only its own types; stage 6's touches
  only backups) and takes the in-memory marks again. One that never took both rows, or never
  left `pending` (the request was cut short before its step-up code was spent), is failed
  (`interrupted`). Lock rows still held by a finished change are removed.
- `start()` resumes each one: take the locks (idempotent for own rows), `unlock --remove-all`
  on both repositories (every restic process of the previous run is gone), then continue:
  before the switch from `prepare` (the plan is reused; `restic copy` skips snapshots already
  copied, restic docs: "Snapshots which have previously been copied between repositories will
  be skipped by later copy runs"; an interrupted copy resumes), after it with `cleanup`. A
  cancel requested before the stop is completed (undo, `cancelled`).
- Shutdown stops the runners where they are; the operation stays `running`.

## Recovery hold

Owner decision of 11 Dec: a central rebuilt from the catalog does no cleanup while the old
central may still be alive. A change open in the restored catalog belongs to the old central,
which may still run it or may have finished it after the catalog was written (then the stale
catalog does not know the new copies, and an undo would forget the only ones left). So such a
change is never resumed and never undone:

- `moves.close_inherited` ends every open change `failed` `recovery_hold`: steps skipped, a
  warning log line, audit `stack.destination.change` (failure), its lock rows removed, no restic
  command on either repository.
- It runs right after `POST /setup/restore/apply` has installed the catalog, at startup in
  `recover()` while the hold is set, and again in `start()` if the hold was set since.
- `request_move` answers 409 `recovery_hold` while the hold is set.
- The hold is read through `Runtime.recovery_hold` (stage 11, `recovery.hold`). No move starts
  while held, so every change open then came with the catalog: no cutoff test is needed.
- The old copies a move left `forget_pending` are forgotten by the maintenance, which waits for
  the confirmation like every forget and prune.

## Delete rule

`DELETE /destinations/{id}` (owner decision of 11 Dec, read conservatively) removes a
destination when no stack is linked to it and nothing is left on it, even when it once held
repositories. Refusals, in this order:

| Code | Condition |
| --- | --- |
| `name_mismatch` (422) | typed name differs |
| `destination_has_copies` | a copy row of its repositories in any state but `forgotten` (live, `forget_pending`: the forget may not have run, `missing`: the repository may list it again), or an unknown snapshot neither removed nor gone (acknowledged or not); the count is in the message |
| `destination_has_stacks` | a stack in the catalogue is linked to it |
| `destination_in_use` | a destination change from or to it is open; a `resource_locks` row, an unfinished or unknown operation, or a grant in force on its repositories; the central maintains one of them or writes to it |

The repository rows are read `FOR UPDATE` (PostgreSQL), as every repository lock taker does,
so work that takes one of them meanwhile is seen. Then, in one transaction: open alerts of
those repositories (integrity check, unknown copies) are closed as gone; the operations bound
to its repositories keep their row with
`repository_id` set to null; the `forgotten` copy rows of those repositories (history only)
are deleted; the repository rows are deleted (grants, maintenance state and unknown-snapshot
rows go by `ON DELETE CASCADE`); links of stacks removed from the catalogue; the destination.
The files on the destination are not touched. A folder or connection change of a destination
that holds repository rows is still refused with `destination_has_repositories`. The common end
(`_remove_destination`) also closes as gone the open alerts keyed by the destination itself
(`destination:<id>` almost full, `catalog:<id>` catalog copy and catalog check).

## Removal from the catalog

`POST /destinations/{id}/forget` (owner decision of 15 Dec) is the way out for a destination
that will not come back, whose copies can neither be moved nor forgotten with restic. Only a
disabled destination is accepted (owner decision of 17 Dec): one whose connection fails is
disabled by hand first. A `PATCH` with only `enabled: false` checks no stored setting, needs no
connection and ignores copies and linked stacks; it is refused only while a grant is in force on
the destination (`destination_in_use`).

Body `{name}` (typed again), admin role, step-up code (`X-Ferryway-Totp`), audit action
`destination.forget` (failures with `{reason}`, success with `{name, repositories, copies,
unknown_snapshots}`; it is a configuration change, so the catalog copy is rewritten).

One step, not "forget the copies, then delete": the destination goes in the same transaction.
Keeping an empty unreachable destination has no use (a stack linked to it could not back up),
its own alerts would stay open, and two typed names and two codes back to back for one intent
are not clearer. Refusals, in this order:

| Code | Condition |
| --- | --- |
| `name_mismatch` (422) | typed name differs |
| `destination_not_disabled` | enabled, whatever its last state (`ok` or `failing`): disabling it first is the administrator's explicit choice |
| `destination_has_stacks` | a stack in the catalogue is linked to it |
| `destination_in_use` | as for the delete (`_not_busy`), plus a started restore (parent operation unfinished or unknown) of one of its copies, also while it waits with its locks released and its operation names no repository |

There is no `destination_has_copies` check: that is the point. Then the same end as the delete
(repository rows `FOR UPDATE` first): open alerts of its repositories and of the destination
closed as gone; operations keep their row without `repository_id`; every copy row of those
repositories deleted, in any state (`ok`, `meta_pending`, pinned, `forget_pending`, `missing`,
`forgotten`); restores keep their row with `copy_id` null (`ON DELETE SET NULL`); repository
rows deleted (unknown snapshots, grants and maintenance state by cascade); links of stacks
removed from the catalogue; the destination; then the supervisor stops its rclone. No restic
or rclone command runs. The answer carries the counts. Web: the button shows only for
administrators and only while the destination is disabled; a failing one shows a hint to
disable it first; typed name, then step-up.

## Deleting the copies left on an old destination

Owner decision of 15 Dec: copies kept on an old destination are protected by retention there
(its newest copy, the last successful one and the last one with data stay), so they never
disappear by themselves and the destination can never be deleted. An administrator deletes
them by hand.

`POST /stacks/{id}/old-copies/delete` with `{destination_id, name}`: admin role, the stack name
typed again, step-up code (`X-Ferryway-Totp`). Answer `202` with the operation id; the web page
opens the operation. Only the stack's repository on that destination is touched, never the
current one. Refused (409 unless noted), each refusal in the audit log
(`stack.old_copies.delete`, failure, the code):

| Code | Condition |
| --- | --- |
| `name_mismatch` (422) | typed name differs |
| `current_destination` | the destination is the stack's current one (its copies follow retention) |
| `no_old_copies` | no live, `missing` or `forget_pending` copy of the stack there (`forget_pending`: chosen by a deletion that stopped halfway; a new request finishes it) |
| `destination_disabled`, `destination_failing` | the old destination is disabled or failing: restic never runs against it; "Remove from catalog" takes such copies out of the catalog, for a failing destination after it is disabled (the message says so) |
| `copy_pinned` | a copy there is pinned: unpin it first |
| `copy_in_use` | a started restore uses one of them (stage 10 `open_copies`) |
| `copy_meta_pending` | a copy's metadata snapshot may still be written (as for a delete by hand) |
| `destination_change_running` | a change of this stack is open |
| `repository_busy`, `outcome_unknown` | the repository is in use: in-memory mark or central writer, a grant, a `resource_locks` row, an unfinished operation on it (a queued forget too) or one with an unknown outcome |
| `recovery_hold` | the central was rebuilt from the catalog and the hold is set |

All checks run before the code is spent; the code is spent in the transaction that creates the
operation, so a refusal leaves it usable and a replayed code creates nothing.

The operation is a stage 9 `forget` (`node_id` null, `repository_id` the old repository,
params `{trigger: "old_copies", destination_id}`), run in a heavy lane under the unified
repository lock (`maintenance.locks.hold`), with two steps:

1. **forget**: `forget_repository(everything=True)`. Under the lock it first checks the stack's
   link again: if the repository's destination is the current one again (a `PUT` back since
   the request), it stops with `current_destination` before anything is marked. Otherwise the
   usual listing and reconcile, then every live copy is chosen, also the ones retention protects;
   pinned copies, copies in use and `meta_pending` copies are left (`refused` in the detail,
   step message `old_copies_refused:<n>`, a warning). `missing` copies (not in the listing taken
   under the lock) become `forgotten` at once. Forget and the second listing are stage 9's, so a
   crash, a failed `restic forget` or a failed second listing leaves `forget_pending` rows. The
   step then fails (`interrupted`, `forget_failed`, or the listing's reason) and nothing is
   pruned; those rows still count as copies on the old destination (the stack's
   `kept_elsewhere`, the eligibility above, the destination delete's refusal), so a new request
   finishes them: still listed, they are forgotten again; no longer listed, they become
   `forgotten` (`leftovers_cleared` in the detail). Step message `old_copies_deleted:<n>`, `n`
   counting forgotten, cleared `missing` and cleared leftover copies. A run whose live copies
   are all refused but that cleared `missing` or leftover copies is `done` with the refusals as
   a warning; with nothing settled it is refused with the first refusal's code.
2. **prune**: stage 9's prune (not forced). Skipped or failed, it leaves the space to a later
   maintenance (step `skipped`, a warning); the operation still succeeds. Message
   `old_copies_space_after_check` when the repository is to verify (`check_failed`: a check
   found errors, or the forget's reconcile found a missing copy): the window only prunes it
   after a check passes, so the space is freed by a later window, not the next one. Message
   `old_copies_space_later` otherwise (the prune failed, or another state): the next window of
   the destination prunes it. Deleting the destination before then leaves the space used on
   its storage. Whether this action should force the prune when nothing live is left there is
   an open owner question.

A busy repository, the recovery hold, or an old destination disabled or failing since the
request when the job starts fails the operation (`busy`, `outcome_unknown`, `recovery_hold`,
`destination_disabled`, `destination_failing`; the destination check runs before rclone or
restic is started) instead of deferring it like other maintenance jobs: the
request was refused while busy, so it is never retried later. It may still wait for a free
heavy lane behind a long check or prune of another repository; the checks under the lock
(current destination, busy, hold) then apply at its real start. A central restart fails a
running one (`interrupted`) and skips a queued one (`central_restarted`), as every forget.
Audit `stack.old_copies.delete` (success: destination, repository, copy count, operation),
then stage 9's own `maintenance.forget` and `maintenance.prune` entries. A "Remove from catalog"
of the old destination committed between the request's checks and the creation of the
operation makes the creation fail on the repository's foreign key: answered `404 not_found`,
audited as a refusal, the code unspent.

The old destination can then be deleted under the Delete rule once nothing else is on it.

## Two repositories in one restic command

`maintenance.restic.pair_command(target, source)`:

- `-r` is the new repository; the old one is `RESTIC_FROM_REPOSITORY` and its password
  `RESTIC_FROM_PASSWORD`. Passwords only in the child's environment, never on the command line
  (both are in the command's hidden values).
- Each stage 5 repository is an rclone remote named `DEST` configured by
  `RCLONE_CONFIG_DEST_*`. restic starts one `rclone serve restic --stdio` child per repository,
  both inheriting the same environment, so the source's variables are renamed
  `RCLONE_CONFIG_SRC_*` and its location `rclone:SRC:…`. The global `-o rclone.program=…`
  applies to both repositories.
- rclone has one CA setting per process (`RCLONE_CA_CERT`), read from the environment as CSV,
  and a CA given there replaces the system roots instead of adding to them (rclone
  `fs/fshttp`: `--ca-cert` builds a new certificate pool). So the setting lists every CA the
  two sides need: both files when both destinations have their own CA; when only one has, its
  file and the system bundle (`SSL_CERT_FILE` of the command or of the central, Python's
  default, then the usual Debian, Fedora and BSD paths); none when neither has. Without a
  system bundle a warning is logged: the side with public certificates cannot be reached.

## Verified (restic 0.20.0, rclone 1.76.1, local repositories, 13 Dec)

Runs of the official binaries (`restic/restic:0.20.0`, `rclone/rclone:1.76.1`):

1. `RESTIC_FROM_REPOSITORY` and `RESTIC_FROM_PASSWORD` in the environment work for `copy` and
   `init --copy-chunker-params`; the new repository got the source's `chunker_polynomial`.
2. `restic copy <id> …` with explicit ids copies only those. A copied snapshot gets a new id,
   keeps `time`, `tree`, `tags`, `hostname`, `paths`, and has `original` = the source id.
   A copy of a copy keeps the first snapshot's id in `original`.
3. A second `copy` skips what was copied ("skipping source snapshot …, was already copied to
   snapshot …"), also through a third repository that holds a copy of the same original.
4. `copy` with an unknown id: exit 1 ("no matching ID found"). Wrong source password: exit 12;
   missing source: exit 10 (the same codes as the target: the prepare step opens the target
   alone first, and the copy step lists the source alone first).
5. `copy --json` prints no JSON in 0.20.0: the mapping comes from `snapshots --json`.
6. `check --read-data <ids>` checks the structure and reads only the packs of those snapshots
   ("read all filtered data": 2 of 6 packs for one of three snapshots).
7. Two rclone remotes `DEST` and `SRC` from the environment, one restic process: `init`,
   `copy`, `snapshots` and `check` work.
8. A `copy` killed with SIGKILL leaves non-exclusive locks on both repositories; a second
   `copy` works despite them; `prune` refuses (exit 11) until `unlock`.

Sources:

- restic 0.20.0, "Working with repositories", section "Copying snapshots between repositories":
  https://restic.readthedocs.io/en/v0.20.0/045_working_with_repos.html
- restic 0.20.0, "Scripting", environment variables (`RESTIC_FROM_*`) and exit codes:
  https://restic.readthedocs.io/en/v0.20.0/075_scripting.html
- `restic copy --help` and `restic check --help` of the 0.20.0 binary.
- rclone, "Environment variables" (remotes from `RCLONE_CONFIG_<NAME>_<OPTION>`, repeatable
  options as CSV) and `--ca-cert`: https://rclone.org/docs/

## Web

- Stack page, Destination section, copies kept on other destinations: one line per destination
  with its live and missing counts and, for an administrator, **Delete these copies**: a
  confirmation that says the newest copy goes too and the copies can no longer be restored,
  the stack name, then the step-up code, then the operation page. Refusals have texts of their
  own (`oldCopiesErrorKey`).
- Stack page, Destination section: choosing another destination for a stack with copies shows
  "What happens to the N copies on <old>?" with the two options and their consequences. Neither
  is chosen beforehand; the apply button stays disabled until one is. Move
  asks for the stack name, then the step-up code, then opens the operation page. Keep saves at
  once. While a change is open the section shows a link to it instead of the form. Copies kept
  on other destinations are listed with their count.
- Copies table: a Destination column once the copies sit on more than one destination.
- Activity: type "Destination change", steps Preparation, Copy, Verification, Switch, Removal
  of the old copies; messages and reasons as above, with texts of their own for a move's
  `interrupted`, `link_changed` and `recovery_hold`. Cancel follows `can_cancel`.
- Restore wizard: a start refused with `destination_change_running` has its own message.

## Tests

- `tests/test_destination_change.py`: `pair_command` (renamed remote, both passwords, CA list,
  nothing secret on the command line); the mapping (chain through `original`, tree and time,
  ambiguity); with real restic on local repositories with one password each: a full move
  (chunker parameters, copies rewritten, leftovers forgotten, old repository empty, locks
  free, audit), a move there and back, cancel during the copy (undo, retry works), cancel
  after the switch refused, a corrupted pack after the copy (`verify_failed`, old side intact,
  new repository to verify), a restart stopped during the copy and during the cleanup,
  refusals (shared row of a backup, in-memory mark, round running, copy in use), restore drafts
  following their copy; a CA on one side only (system bundle added); a cancel and a restart
  while a `restic copy` is running (the process is killed; the copy resumes without copying a
  snapshot twice); the recovery hold (catalog restore, startup, hold set before the runners
  start); a request cut short, an error other than busy while taking the locks, the final
  state removing the lock rows; a link changed meanwhile (`link_changed`); an unusable
  destination naming its side; a backup in flight seen by the `PUT`.
- `tests/test_restores.py`: a restore cannot start during a move; a started restore whose copy
  was re-pointed fails `preflight_stale` before the stack is stopped.
- `tests/test_destinations_api.py`: the delete rule step by step (copies `forget_pending`,
  `missing`, unknown snapshot, backup bound to the repository, lock row, change towards it),
  then the delete with the repository row and the copy history removed and the operation kept.
- `tests/test_destination_change_api.py`: keep (409 without a choice, the copy stays listed
  with its destination, operation recorded, delete refused with `destination_has_copies`),
  move (step-up, typed name, `no_copies`, `same_destination`), a busy refusal that leaves the
  step-up code unspent, and with real rclone and restic a move end to end through the
  central's own rclone remotes and derived passwords, with no password in logs or answers,
  after which the emptied old destination is removed.
- `tests/test_destination_change_api.py`, copies left on an old destination: the refusals
  (`current_destination` before and after the change, no step-up code, `name_mismatch`,
  `copy_pinned`, `copy_meta_pending`, `repository_busy` twice with the same code and no
  operation created, `no_old_copies`, each refusal audited); with real rclone and restic, two
  copies kept on the old destination and one on the new: the operation (`forget`, steps
  forget and prune done, `old_copies_deleted:2`) leaves the old repository with no snapshot,
  the newest (protected) copy included, the old rows `forgotten`, the new copy `ok`, an audit
  entry, then the old destination is deleted.
- `./dev py-test-restic` now also provides rclone 1.76.1 (`FERRYWAY_TEST_RCLONE`).
- Web: `destinations.test.ts` (keep with no preset choice, move with name and step-up, change
  in progress, the new refusal codes; deleting the copies on an old destination with the
  name and step-up, a busy refusal, nothing offered to an observer), `activity.test.ts` (a
  move's own reasons).

## Owner questions (defaults adopted)

1. A move takes only the copies on the stack's current destination. Copies left on an earlier
   destination by a "keep" stay there. Default: yes; moving those too would be a separate
   action.
2. Copies kept on the old destination follow the stack's retention policy on that repository,
   which never gets new copies: "keep the last N" there keeps the last N old copies forever.
   Retention applies unchanged per repository, and the most recent and the last successful
   copy there (and the last copy with data) stay protected. Decided 15 Dec: an administrator
   deletes all of them by hand (stack name, step-up code; see Deleting the copies left on an
   old destination), after which the destination can be deleted. The refusal
   `destination_has_copies` and the manual point there.
3. A destination whose repositories were emptied by moves can be deleted (Delete rule). Its
   repository rows go with it, and so do the `forgotten` copy rows of those repositories
   (the 180-day history of copies that no longer exist); keeping them would need the
   destination row kept (a migration). Default: removed, operations kept without the link.
4. While a move runs, backups of the stack wait; a round's backup of that stack expires after
   the round's queue deadline. Default: accepted; the move is refused while a round runs.
5. The move is refused while a round runs anywhere, not only one with this stack. Default: the
   conservative rule.
6. No alert event for a failed move (Activity shows it). Default: none; the specification's
   event table has none.
7. A CA given to rclone replaces the system roots. During a move both rclone processes get
   the same CA list: both CAs when both destinations have one, the one CA plus the system
   bundle when only one has. So each side also trusts the other side's CA (or the system's).
   Default: accepted.
8. After its switch, a move's cleanup (forget and prune on the old repository) can overlap a
   backup round; only the request is refused while a round runs. The old repository gets no
   new backups after the switch, so the overlap is harmless. Default: accepted.
9. A `missing` copy row (the repository no longer lists it) blocks the delete of its
   destination, since a later listing may find it again (stage 9 treats it so). On an old
   destination, deleting its copies clears such rows (`forgotten`; a snapshot listed again
   later is one of our leftovers and is forgotten again). On a current destination nothing
   clears them yet. Default: blocks.
10. Deleting the copies on an old destination refuses pinned copies (unpin first) rather than
    deleting them with the others. Default: refuse; the pin is an explicit choice to keep.
11. That deletion leaves unknown snapshots on the repository alone (they have their own delete
    by hand), so they still block deleting the destination. Default: untouched.
12. It runs in a heavy maintenance lane and may wait there behind a long check or prune of
    another repository. Default: accepted (the rechecks under the lock make a late start safe).

## Open technical points

- Timings on remote destinations (SMB, SFTP, FTP, S3) are not measured; the 24 h limits are
  first values.
- Moves of very large repositories read every copied pack once more for the verification.
- `destination.change` operations that ended over 180 days ago are purged with their steps and
  logs by the stage 9 hourly purge (`maintenance.purge_history`), like its own types.
- The CA list for a destination with its own CA and one with public certificates follows
  rclone's source (`fs/fshttp`); it has not been run against a TLS destination with 1.76.1.
