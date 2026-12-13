# Destination change of a stack with copies

Owner decision of 11 Dec (specification, decision log): the destination of a stack that already
has backups may change. At each change the administrator chooses:

- **move** the old copies to the new destination: copied with restic, verified, then removed
  from the old destination;
- **keep** them on the old destination, where they stay listed and restorable.

A second decision of the same day keeps a destination with linked stacks from being deleted;
this design extends that rule to linked copies.

Before this change, `PUT /stacks/{id}/destination` refused any change while the stack had a
repository on its current destination (stage 5 point 7, 409 `stack_has_repository`).

## Scope

- Central: `ferryway_central/moves/service.py` (operation type `destination.change`), the
  two-repository restic command (`maintenance/restic.py`, `pair_command`), API changes in
  `api/destinations.py`, `api/operations.py` and `api/backups.py`, startup wiring in `app.py`.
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
  checks its repository).
- Recorded as a `destination.change` operation that is final at once (`succeeded`, one step
  `switch`, message `copies_kept:<n>`), so the change shows in Activity and in the audit log
  (`stack.destination`, detail `copies: kept`).
- "Apply retention now" (`POST /stacks/{id}/retention/apply`) starts one forget per repository
  of the stack that holds live copies, the current destination's first (`operation_id`; all of
  them in `operation_ids`). A repository that refuses (busy) is skipped and named in the audit
  detail; its copies wait for the next maintenance window. Before, the endpoint picked one
  repository, which with copies on two destinations could be either.
- No step-up code: nothing is deleted, as for the first choice of a destination.
- No repository lock: a backup past its preparation finishes in the old repository (its copy
  stays there, like the others); a queued backup binds its repository when it starts, so it goes
  to the new destination. A backup bound to the old repository whose preparation has not yet
  checked it fails with `destination_changed` ("start the backup again"); nothing was stopped.
  The other users of an existing copy (stage 6 metadata rewrite, stage 9, stage 10) use the
  copy's own repository and are not affected.

### Move (`POST /stacks/{id}/destination/move`)

Admin role, step-up code (`X-Ferryway-Totp`, spent in the transaction that creates the
operation) and the stack name typed again (it deletes the old copies). Answer `202` with the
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
| `repository_busy`, `outcome_unknown` | either repository lock is not free (see Locks) |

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
`snapshot_conflict`, `internal_error`, `interrupted`. Log lines are the central's own text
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
5. Restore plans not started yet (`draft`, `checking`, `ready`) of a moved copy take its new
   repository and snapshot ids. Started restores cannot exist: `copy_in_use` and the shared
   repository row refuse the move.
6. The stack's link moves to the new destination; the step `switch` becomes `done`; audit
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
sweep. A refusal at the request removes the operation it had just created.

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
  only backups) and takes the in-memory marks again. One that never took both rows is failed
  (`interrupted`).
- `start()` resumes each one: take the locks (idempotent for own rows), `unlock --remove-all`
  on both repositories (every restic process of the previous run is gone), then continue:
  before the switch from `prepare` (the plan is reused; `restic copy` skips snapshots already
  copied, restic docs: "Snapshots which have previously been copied between repositories will
  be skipped by later copy runs"; an interrupted copy resumes), after it with `cleanup`. A
  cancel requested before the stop is completed (undo, `cancelled`).
- Shutdown stops the runners where they are; the operation stays `running`.

## Delete rule

`DELETE /destinations/{id}` now refuses first with 409 `destination_has_copies` while live
copies (`ok`, `meta_pending`) of any stack are linked to its repositories, with the count. The
existing refusals follow unchanged: `destination_has_repositories` (any repository row, also
emptied ones) and `destination_has_stacks`.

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
- rclone has one CA setting per process (`RCLONE_CA_CERT`). When both destinations have their
  own CA, both files are listed (rclone reads a repeatable option from the environment as CSV).
  Each rclone child then trusts both CAs.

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

- Stack page, Destination section: choosing another destination for a stack with copies shows
  "What happens to the N copies on <old>?" with the two options and their consequences. Move
  asks for the stack name, then the step-up code, then opens the operation page. Keep saves at
  once. While a change is open the section shows a link to it instead of the form. Copies kept
  on other destinations are listed with their count.
- Copies table: a Destination column once the copies sit on more than one destination.
- Activity: type "Destination change", steps Preparation, Copy, Verification, Switch, Removal
  of the old copies; messages and reasons as above. Cancel follows `can_cancel`.

## Tests

- `tests/test_destination_change.py`: `pair_command` (renamed remote, both passwords, CA list,
  nothing secret on the command line); the mapping (chain through `original`, tree and time,
  ambiguity); with real restic on local repositories with one password each: a full move
  (chunker parameters, copies rewritten, leftovers forgotten, old repository empty, locks
  free, audit), a move there and back, cancel during the copy (undo, retry works), cancel
  after the switch refused, a corrupted pack after the copy (`verify_failed`, old side intact,
  new repository to verify), a restart stopped during the copy and during the cleanup,
  refusals (shared row of a backup, in-memory mark, round running, copy in use), restore drafts
  following their copy.
- `tests/test_destination_change_api.py`: keep (409 without a choice, the copy stays listed
  with its destination, operation recorded, delete refused with `destination_has_copies`),
  move (step-up, typed name, `no_copies`, `same_destination`), and with real rclone and restic
  a move end to end through the central's own rclone remotes and derived passwords, with no
  password in logs or answers.
- `./dev py-test-restic` now also provides rclone 1.76.1 (`FERRYWAY_TEST_RCLONE`).
- Web: `destinations.test.ts` (keep, move with name and step-up, change in progress).

## Owner questions (defaults adopted)

1. A move takes only the copies on the stack's current destination. Copies left on an earlier
   destination by a "keep" stay there. Default: yes; moving those too would be a separate
   action.
2. Copies kept on the old destination follow the stack's retention policy on that repository,
   which never gets new copies: "keep the last N" there keeps the last N old copies forever.
   Default: retention applies unchanged per repository; the administrator deletes old copies
   by hand when wanted.
3. A destination whose repositories were emptied by moves still cannot be deleted
   (`destination_has_repositories`: the repository rows and their history stay). Default:
   unchanged.
4. While a move runs, backups of the stack wait; a round's backup of that stack expires after
   the round's queue deadline. Default: accepted; the move is refused while a round runs.
5. The move is refused while a round runs anywhere, not only one with this stack. Default: the
   conservative rule.
6. No alert event for a failed move (Activity shows it). Default: none; the specification's
   event table has none.
7. When both destinations have their own CA, the rclone processes of a move trust both.
   Default: accepted.

## Open technical points

- Timings on remote destinations (SMB, SFTP, FTP, S3) are not measured; the 24 h limits are
  first values.
- Moves of very large repositories read every copied pack once more for the verification.
- `destination.change` operations are not purged after 180 days (stage 9 purges its own types,
  stage 6 backups): to add with the next purge change.
