# Phase 3, block 1: automatic restore test

Goal (specification "Test di ripristino"): Ferryway proves by itself that copies can be restored.
It restores the latest copy of one stack into temporary volumes, checks it and removes them. The
stack is never stopped or touched. Phase 3 lives on the local branch `p3-integration`, not pushed.

## Decided by the owner

- An automatic, periodic restore test: a stack restored into a temporary volume, checked and
  removed (1 Dec).
- It runs on the stack's node, or on a test node chosen in the settings (28 Dec).

## Followed from the specification (proposals)

- Once a month, configurable. Each time the stack tested longest ago, at random among equals.
- Steps: latest copy, temporary volumes with a reserved prefix and a label, `restic restore
  --verify`, comparison with the copy's manifest, removal, outcome and duration recorded.
- The stack page shows the last tested restore. A failed test raises `restore_test_failed`
  (critical). Volumes left by an interrupted test are removed when the agent starts.
- It checks the data, not that the application starts.

## Technical choices

1. **One agent operation, `restore.test`**, creates, restores, counts and removes. The clean-up
   then does not depend on the central or on the connection. Reusing `restore.volume.create` and
   `restore.data` would need a removal order from the central after every failure.
2. **One item at a time**, its volume removed before the next one: the space needed is that of the
   largest item, not of the stack. Bind folders are restored into a volume, never on the host.
3. **Space first.** The central sends the size of each item. Before restoring, the agent reads the
   free space where the temporary volume lives; it refuses (`NO_SPACE`) unless the item fits with
   10% of the disk, at least 1 GiB, left free.
4. **Names.** Volumes are `ferryway-test-<operation id>-<n>` with the label
   `io.ferryway.restore-test=<operation id>`. Removal needs both, so a volume of the user is never
   removed. `restore.volume.create` and `restore.data` refuse the prefix.
5. **Comparison in the central**, against the manifest and under its rules: regular files, their
   bytes, directories and symlinks per item. Other nodes are reported and not compared: restic
   records sockets and does not create them again.
6. **Nested bind folders** go to the longest path in the manifest, while restoring the outer
   folder brings the inner one too: only outer folders are restored, and expected counts are added.
   A bind of a single file has no restic subfolder: its parent is restored with `--include` for
   that name only (tried with restic 0.20.0, names with `*`, `[` and `\` included).
7. **Not testable:** definition-only copies, hot copies, copies without a manifest, network
   volumes (recreated only). Incomplete copies are tested: the manifest lists what was saved.
8. **When.** The automatic test is due when the last automatic one began at least the interval ago.
   It starts in the 24 hours after the maintenance window opens (the window is weekly and its own
   work may be long), never while a round or the maintenance runs. It takes the node (exclusive)
   and the repository (shared) like any long operation. With the default 30 days it runs at the
   first window after them. A round waits for the node, it does not skip the stack.
9. **Not run is not failed.** A stack whose node (or the test node) is not connected, or has an
   agent without `restore.test`, is not chosen; the settings page says why nothing could be
   tested. A test the node never ran (busy, refused), cut by a restart of the agent, or whose
   outcome is lost ends `not_run` with no alert and is tried again, after 15 minutes, while the
   24 hours last. Every other end but success or cancel raises the alert with its reason.
10. **History** in its own table, `restore_tests`: operations expire after 180 days, the date of
    the last tested restore must not.
11. **Test now** for one stack (administrator): added by us, not in the specification; needed to
    repeat a failed test without waiting a month.

## Data

- `restore_tests`: stack, copy (null once purged), node, operation, requested by, started,
  finished, outcome (`open`, `passed`, `failed`, `cancelled`, `not_run`), reason, files, bytes, time of
  the copy.
- Settings: `restore_test.enabled` (true), `restore_test.interval_days` (30, from 7 to 365: the window is weekly),
  `restore_test.node_id` (null: the stack's node).

## API

- `GET`/`PUT /settings/restore-test`; the answer adds the next date and why nothing is testable.
- `POST /stacks/{id}/restore-test` (administrator), `GET /stacks/{id}/restore-tests`.

## Proofs

- Agent, fake engine: volumes removed after success, failure and cancel; labels and prefix both
  needed at the start-up clean-up; space refusal writes nothing.
- Agent, real Docker and restic: a good copy passes; a repository damaged on purpose fails; no
  volume left; the source volume unchanged.
- Central: choice, interval, window, comparison with nested folders, alert opened and closed,
  lost connection, restart.
- End to end: starts by itself, no volume left, damaged copy fails and alerts (specification).
