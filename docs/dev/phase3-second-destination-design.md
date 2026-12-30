# Second destination of a stack

Phase 3. The specification: the node writes only to the main destination; the central feeds the
second one with `restic copy` after the stack has started again, so the stop does not grow; the
same retention rules apply there; when the main destination is lost, the second one becomes the
main one. Status: central, web and manual written.

## Points

1. **Choice.** Each stack may have one second destination besides its main one (owner
   decision, below). It must be active and different from the main one. No second destination by
   default.
2. **Data.** Table `stack_second_destinations` (stack, destination, since, last success, last
   failure and its reason). A second copy is a `backup_copies` row in the second repository, with
   `origin_copy_id` = the main copy and no operation of its own. What works per repository
   (forget, prune, check, unknown copies, catalog copy, restore from a copy's own repository) then
   works on it unchanged.
3. **What must tell the two apart.** The list of copies shows one line per backup with its
   places, not two copies. "Last copy", "incomplete copy of the day", rounds, estimates and the
   parent of the next backup look at the main repository or at rows without `origin_copy_id`. The
   restore test uses the main copy.
4. **Repository.** Created at the first copy with `init --copy-chunker-params` from the main one
   (`moves/service.py` does this already), so the second can become the main without a full upload.
5. **Operation `copy.second`**, run by the central, no node: prepare, copy, verify, record. It
   takes the missing copies of the stack that retention keeps, newest first, skipping hot and
   image copies of a migration. `restic copy` skips what is already there, so a broken run is
   simply repeated.
6. **Verify.** Each planned snapshot maps to exactly one in the second repository (key, tree,
   time: `build_mapping`), then `check` of the structure. Not `--read-data` at every copy: it
   would read the whole copy again from the second destination each time. The weekly check reads
   its share there as on any repository.
7. **When.** A sweep every minute finds the stacks with a complete copy missing there. It never
   starts while a round runs: the network belongs to the backups, so the stops do not grow (a
   copy already running when a round starts goes on). One at a time in the installation. Never inside
   a backup: a failure here changes neither its outcome nor its stop.
8. **Locks.** SHARED on the main repository, no node lock: backups and restores go on, its
   maintenance waits. The second repository is held alone, through the maintenance lock: the
   scan for unknown copies skips it until the rows are written. Rows are written every 10
   copies. After a restart nothing resumes: the operation ends `interrupted` and the sweep plans
   again. A cut between copy and rows leaves snapshots without a row until that next run.
9. **Retention.** The stack's rules run on the second repository by its own list. A pin applies
   to both places. A copy that retention removed from the main one is not copied afterwards. The
   last good copy is protected in each repository.
10. **Failure.** Tried again after 15 minutes, then 1 hour, then every 6 hours. Alert
    `second_copy_failed` (High) when a copy has been missing there for 24 hours; it closes when
    none is missing.
11. **Becoming the main one.** Action on the stack, with the stack name and the second factor:
    the second destination becomes the main one and the old main is unlinked. Its copies stay
    listed as `keep` does (`destination-change-design.md`). For a lost destination, the same for
    every stack that has it as main. Copies that existed only on the lost one are named first.
12. **Removing the second destination.** Copies there are kept and stay restorable, or are
    deleted with the existing "delete the copies left" path. A destination used as second counts
    as in use and cannot be deleted.
13. **Move of the main destination.** Not to the stack's second destination: point 11 is the way.

## Owner decision (28 Dec)

The second destination is chosen per stack: the same destination can be the main one for a stack
and the second for another. A destination has no fixed role; the `role` column stays `primary` and
is not shown.

## Tests

- Unit and service: choice and refusals, plan of the missing copies, mapping, retry times, alert
  opened and closed, retention and pins in both places, promotion, restart of the central.
- With the real restic: two repositories, a copy repeated after a kill, promotion followed by a
  backup that adds no data already there.
- End to end (`FW_E2E_PART=second-destination`): copies reach an SFTP second destination by
  themselves with the stack untouched; the main one is disabled, the second takes its place, its
  copy passes a restore test and the next backup goes there; then the way back.
