# Stage 10 design – restore orchestration (central)

Contract for stage 10, central side. Behaviour source: specification sections "Ripristino" (three
modes, steps of the in-place restore, rules, recreating the stack, recreating without Portainer),
"Definizioni degli stack" (sources, secrets), "Migrazione" (single node guarantee, rollback order,
used here only where the restore decisions of 10 Dec point to it), "Percorso dei dati e cifratura"
(one permission per request), "Modello dei dati" (operation, step, copy kinds), "Centrale" (actions
that ask for the 2FA code again, audit), "Interfaccia web" (restore wizard, typed names),
"Conservazione" (copies made before a restore kept 14 days), "Agente" (fixed operations, guaranteed
restart).

Owner decisions used:

- A copy is chosen and put back into a volume, also on another node (1 Dec).
- Definitions come from Portainer. On nodes without Portainer, the one read from Docker and saved
  with the copy is used (1 Dec).
- On nodes without Portainer, Ferryway recreates the stack itself (10 Dec).
- A node reaches a repository only while an operation assigned to it is in progress on that
  repository, and only read-only for a restore (10 Dec).
- A stack restored in full on another node stays the same stack: it changes node and keeps its
  repository, rounds and history (10 Dec).
- If the origin node is reachable and the stack is running, Ferryway stops it and sets its restart
  policy to "no" before the restore (10 Dec).
- A stack never runs on two nodes at once (1 Dec).
- Restart is guaranteed, with a check that the application is back up (1 Dec).
- Only one long operation runs per node at a time (9 Dec).
- Two roles: only administrators launch operations (10 Dec).
- 2FA is mandatory (10 Dec).

Inputs this design builds on. Each is cited by stage and point.

- The stage 10 agent design (`docs/dev/stage10-design.md`): the six `restore.*` operations, the
  metadata snapshot layout, the host-access rule, and its integrator note 0 (no standalone stop or
  start operation).
- Stage 6: the operation lifecycle, locks, journal, health rule and copy model.
- Stage 5: data grants, repository states and the permission endpoint.
- Stage 4: inventory, stack keys, definition versions and the Portainer client.
- Stage 7: alert hooks.
- Stage 11: the catalog copy.
- The retention module (`retention/policy.py`): the `pre_restore` copy kind, kept 14 days.

In:

- The restore plan and the restore operation (parent).
- The preflight checks.
- The three modes as sequences of agent operations under one set of locks.
- The new agent operations `stack.stop` and `stack.start`. They specify the missing standalone
  stop and start that the agent design flagged as blocking.
- Two check-only agent operations.
- The Portainer recreate route.
- The identity move of a stack to another node, and the key claims that keep inventory from
  duplicating it.
- What happens to a stack left on the origin node.
- Cancel, central restart and "outcome unknown" during a restore.
- API, restore wizard, progress page, audit, tests.

Out:

- The agent side of the `restore.*` operations (stage 10 agent design).
- Image export and import (migration, phase 2).
- Removing old containers or volumes from a node (migration phase D, phase 2).
- Browsing a copy and downloading one file (specification: outside version 1).
- The automatic restore test (phase 3, it reuses the parts named here).
- Live-update WebSocket (pages poll, as in stage 6).

Closes acceptance tests:

- **P12:** an in-place restore brings the volumes back identical to the copy, checked with file
  hashes.
- **P13:** a restore on another node recreates a working stack, both with and without Portainer.

## Resolved

Technical points settled here. None of them changes an owner decision. Where a point touches a
choice that belongs to the owner, it says "default adopted": that default is in force until the
owner decides otherwise.

1. **One parent operation per restore.** A restore is an `Operation` of type `restore`, with one
   `restore` row holding the plan. The parent holds the locks and has its own steps. Every agent
   call is a child operation (`parent_id` = the parent) with its own id, delivery deadline, journal
   and result, so the stage 6 lifecycle ("outcome unknown", Resync, late results, admin close)
   applies to each child unchanged. The parent sends the next child only after the previous
   child's result (stage 10 agent design, central contract).
2. **Children run under the parent's locks.** The parent takes all its locks in one transaction
   when it leaves `waiting`. The locks are:
   - the target node, exclusive;
   - the origin node, exclusive, when the origin is reachable and differs from the target;
   - the stack's repository, shared (stage 6: shared between backups and restores, exclusive for
     prune and check).

   A child is dispatched when its parent is `running` and holds the lock of the child's node. The
   child takes no lock itself. Locks are released when the parent reaches a final state, and also
   while the parent waits for a person or for Portainer (point 15). An `unknown` child keeps its
   parent's locks, as in stage 6.
3. **The dispatcher's re-checks for restore children are different.** Stage 6 skips an operation
   whose stack is gone, whose node is revoked, or whose stack is not on that node. Those checks
   would kill mode 3, which exists for a lost node. A child is re-checked like this instead:
   - its parent is `running` and not cancelled;
   - its node is active (not revoked) and connected;
   - for an origin child, the origin is still the stack's current node.

   The stack may be `missing` and its node revoked or deleted. A child on a disconnected node
   waits up to its delivery deadline, then follows the stage 6 rule for an unsent operation.
4. **Data grants hang on the children.** Every child that reads the repository gets a stage 5
   `read` grant (GET and HEAD only, restic `--no-lock`). The grant is created in the transaction
   that marks the child `sent` and ended by its result.
   - Child types that read: `restore.data`, `restore.data.check`, `restore.images.check`,
     `restore.stack.recreate`, `restore.stack.check`.
   - `expires_at` = delivery deadline + the child's `timeout_s` (or the type's default) + 10 min.
     The stage 5 default (deadline + 10 min) would cut a restore that may legitimately run 24 h.
   - The read grant may go to a node that is not the stack's node (stage 5, point 19).
   - `restore`, `stack.stop`, `stack.start`, `restore.volume.create`, `restore.network.create`
     and `restore.restart_policy` never get a grant. They join the stage 5 list of types for which
     `grants.create` refuses a read grant.
   - The safety copy is a stage 6 `backup` child with its normal `write` grant on the stack's own
     node.
5. **Safety copy first, then stop (specification order).** The safety copy is an unmodified stage 6
   backup, a child with `copy_kind = pre_restore`. It stops, copies and restarts the stack, and
   keeps the 14-day rule of the retention module. Then `stack.stop` stops the stack again for the
   write. Two short stops instead of one is the price of not changing the backup operation and the
   owner decision on guaranteed restart. Changes made between the two stops are not in the safety
   copy. The window is seconds, and the restore replaces that data anyway. A single-stop variant
   (a backup that runs inside a hold) is listed under "Open technical points".
6. **Standalone stop and start are agent operations built on a "hold"** (section "New agent
   operations"). `stack.stop` writes a journal entry before the first stop, like the stage 6 backup,
   and leaves the stack stopped and held. `stack.start` releases the hold.
   - A hold of purpose `restore_in_place` follows the guaranteed-restart rule. The agent starts the
     stack by itself when the hold has been idle for `hold_idle_timeout_s` (no long operation running
     on the node), and at once when the agent or the node restarts.
   - A hold of purpose `relocate` never restarts by itself: a stack never runs on two nodes. It is
     released only by `stack.start`.
7. **Restart policy "no" around every in-place write.** Mode 1 always sets the restart policy to
   "no" inside `stack.stop`. Otherwise a node reboot while volumes are half written would let Docker
   start `always` containers on that data. The previous policies are put back by `stack.start`.
   The agent keeps them in its journal (stage 10 agent design, point 18); the central keeps a copy
   on the restore row as a fallback.
8. **The origin always gets restart policy "no" in mode 3,** even when its stack is already stopped.
   Docker starts an `always` container again after a daemon restart even if it was stopped by hand,
   so "stopped" alone does not keep the stack from running on two nodes. The owner decision says
   "when running". Setting "no" on a stopped stack is the same guarantee, applied to a case the
   decision did not name.
9. **The safety copy is never skipped silently.** It is on by default. Skipping it needs a separate
   tick in the confirmation step, with the consequence spelled out, and it is audited
   (`skip_safety_copy`). A stack whose containers all exist but are stopped is backed up normally
   (stage 6 stops nothing and starts nothing). A stack the stage 6 backup cannot take, such as a
   Compose project whose containers are gone (stage 6 refuses an unknown stack key or a volume
   mounted by no container of the stack), gets a red `safety_copy` check: the restore can start only
   with the explicit skip. If the safety copy fails at run time, the restore stops before anything
   is written.
10. **In-place restore that fails after writing started: the stack is restarted (default).** This
    follows the specification's guaranteed-restart rules. The operation ends `failed`
    (`data_failed`), and the progress page says that the volumes may be partly restored and offers
    "Restore the safety copy" and "Retry". If the stack is not healthy afterwards, the critical
    `stack_not_restarted` alert goes out. Default adopted; the alternative (keep the stack stopped
    after a partial write until an administrator decides) is left to the owner.
11. **Checks are operation types, not flags.** Before a node changes, the central runs:
    - `restore.data.check`: the checks of `restore.data` (live state, ownership, in use, used
      outside the stack, probe for paths and emptiness, sources in the copy), without writing.
    - `restore.stack.check`: the checks of `restore.stack.recreate` (definition dump, names, images
      present, files that differ, host-access rule), without writing or creating anything.

    A flag such as `dry_run` on the existing messages would be ignored by an agent that does not
    know it (proto3 ignores unknown fields), and that agent would write. A new type is answered
    `UNKNOWN_TYPE` by such an agent instead. When a check type is unknown, the preflight marks that
    check "not available on this agent version" (yellow). Execution stays safe: `restore.data` and
    `restore.stack.recreate` repeat every check themselves and fail before writing.
12. **Recreate route follows the arrival node (specification).** On an arrival node linked to a
    registered and reachable Portainer instance, the stack is created through the Portainer API
    with the definition saved with the copy, when that definition can be expressed as a Portainer
    stack (rules under "Portainer route"). Otherwise, and on every node without Portainer, the agent
    recreates the stack:
    - `compose_files` source when the copy's Compose files are complete and pass the checks;
    - otherwise `docker_description`.

    A copy that Portainer cannot take falls back to the agent and shows the reason (default
    adopted; the alternative is to refuse the restore on that node).
13. **Identity intent is persisted before anything is recreated.** When the parent of a mode 3
    restore starts, it writes a `stack_key_claim` (kind `reserved`) for the stack's expected key on
    the arrival node. Inventory processing (stage 4) never creates a new `Stack` for a claimed key.
    So a central crash, or an inventory that arrives before the switch, cannot produce a second
    stack. The switch (point 14) turns the claim into the stack's own key on that node. A
    rollback turns it into a `remnant` claim.
14. **Identity switch.** In one transaction:
    - the `Stack` row gets `node_id` = arrival and `key` = the key returned by the recreate (or the
      expected key for the Portainer route);
    - its Portainer link changes when the Portainer route was used;
    - a `stack_node_history` row is written;
    - the origin key becomes a `remnant` claim;
    - the stack's `waiting` operations still on the origin are moved to the arrival node;
    - audit `stack.node_change`.

    The repository, destination, rounds, copies, definition versions and history stay on the same
    row. Stage 6 passes `--parent` explicitly, so the next backup on the new node is incremental.
    Definition reads and inventories of both nodes are requested right after.
15. **No lock is held while waiting for Portainer, and the run never waits for a person.** The
    parent releases its locks when it pauses in `waiting_portainer` (point 25) and takes them again
    before going on. The agent holds stay in place meanwhile: the origin stays down. Every question
    for a person is asked before the start. A recheck difference that would need a new answer fails
    the parent with `preflight_stale` before anything changes, and the page offers "Check again".
16. **Backups during a restore.** When the parent takes its locks:
    - a `waiting` backup of the same stack ends `skipped` (`restore_in_progress`, audited);
    - a `sent` or `running` backup makes the parent wait for the node lock, as any operation does;
    - an `unknown` backup refuses the start (`outcome_unknown`, stage 6 rule: no new work on a
      stack while an outcome is unknown).

    While the parent is open, "back up now" for that stack answers 409 `restore_in_progress`, and a
    round skips the stack with the same reason (stage 8 counts it as not succeeded, so that round
    sends no heartbeat ping). This also keeps the stage 6 partial unique index (one open backup per
    stack) free for the safety copy.
17. **Copy and repository requirements.**
    - The repository must be `ready` or `check_failed` (stage 5, point 19: a failed check does not
      stop restores).
    - `missing`, `password_mismatch` and `unreachable` are red.
    - Copy `status = ok` is required for mode 3: the agent reads the definition from the metadata
      snapshot.
    - A `meta_pending` copy can be used for modes 1 and 2 (data only). The items then come from a
      `restic ls` of the data snapshot's top folders instead of the manifest.
    - An incomplete copy (`complete = false`) is a yellow warning with its unreadable count.
    - Copies are read again at start. A copy removed by retention since the plan was made fails the
      start (`copy_gone`).
18. **Items.** The manifest's `items[]` (stage 6 copy model) lists volumes and bind folders.
    - Network volumes (NFS, CIFS, plugin) are "recreate only": mode 3 creates them with the saved
      driver options, and no data is written.
    - In mode 1 the user restores all items (default) or picks some. Items not picked are left
      exactly as they are.
    - A stack volume that is not in the copy is never touched and is listed for information.
    - A copied volume that no longer exists on the node is created again in mode 1 (same name,
      driver, options and Compose labels from the copy's description), or the user unticks it.
19. **Mode 2 targets are always new.** A volume target must not exist on the node. The default name
    is `<volume>-restore-<yyyymmdd-hhmm>` in the installation's time zone (agent design owner
    question 3), and the user can edit it. The name follows Docker's rule
    (`[a-zA-Z0-9][a-zA-Z0-9_.-]*`), at most 128 characters.
    - New volumes get the label `io.ferryway.restored-from=<copy id>` and no Compose labels, so no
      project adopts them.
    - A bind folder goes into a new volume as well (`<stack>-<path slug>-restore-<date>`, where the
      slug is the path with `/` turned into `_`, cut to 48 characters plus 6 hex of its SHA-256).
      Writing it back to its own host path would touch the stack, which mode 2 promises not to do.
      This needs the new item kind `BIND_TO_VOLUME` (section "Requested additions"). On an agent
      without it, the check answers `INVALID`, and the wizard says that bind folders need a newer
      agent for this mode.
    - `restore.volume.create` answering `existed` in mode 2 fails the restore before anything is
      written (`target_exists`).
20. **Non-empty targets need explicit confirmation.**
    - Mode 1: the typed stack name is the confirmation, as in the agent design, point 9.
    - Mode 3: each existing non-empty volume or bind folder on the arrival node is listed by
      `restore.data.check`. The user ticks each one, and only ticked targets get
      `overwrite_nonempty`. Any unticked non-empty target blocks the start.
    - Mode 2: targets are new, so the question never arises.
21. **Files that differ (agent Compose route).** `restore.stack.check` lists them. The user must tick
    "overwrite these files" (paths listed, content never shown), or the plan switches to the
    description route. `confirm_overwrite_files` is sent only after that tick.
22. **Host-access refusals** (`unsafe_setting`, agent design point 24) are red in the preflight, with
    the list of settings and a link to download the definition (stage 4 download, admin and step-up).
    The stack is then recreated by hand (agent design owner question 4).
23. **Images (phase 1).** `restore.images.check` with `pull = true` runs in the preflight, so images
    are pulled on the arrival node before the origin stops.
    - `unavailable` blocks the start.
    - An image that exists only in the repository (a `copy_kind = image` copy) needs the migration
      stage's import, which phase 1 does not have. The preflight says to load the image on the node
      by hand and run the checks again.
    - `differs_from_copy` is informational.
    - In the Portainer route the Engine pulls through Portainer's own registry settings. The
      agent's check is still the gate: an image the agent cannot see or pull blocks.
24. **Ports and architecture are warnings.**
    - Published ports of the definition that are already published by a running container on the
      arrival node (from the arrival node's inventory, `PublishedPort`) are yellow. Ports held by
      processes outside Docker are not visible.
    - A different `architecture` between the copy's node and the arrival node is yellow. The image
      check is what blocks.
    - Free disk space is not checked in phase 1 (the check operation belongs to migration). A full
      disk makes `restore.data` fail, and the failure path applies.
25. **Portainer down.** Data restore goes on (specification). After the data step, a Portainer route
    pauses in `waiting_portainer`:
    - locks are released;
    - the API is tried again every 2 minutes for 24 h;
    - the identity is not switched;
    - the origin stays held.

    The page offers "Try now" and "Recreate with Ferryway instead" (agent route). After 24 h the
    parent takes the failure path (`portainer_unavailable`).
26. **Portainer stack creation** is the central's call (`portainer/` client from stage 4), never an
    agent operation: `POST /api/stacks/create/standalone/string?endpointId=<arrival endpoint>`.
    - Body: `name`, `stackFileContent` and `env` (`[{name, value}]`).
    - Values are decrypted in memory, sent over the instance's verified TLS, and never logged or
      audited.
    - The answer's `Id` is stored as `portainer_stack_id`.
    - A stack that came from Git is created as a string stack from the file saved with the copy.
      The page notes that the Git link is not restored and shows the repository URL (without
      user-info) so the admin can link it again in Portainer.
    - A Portainer answer is never forwarded to the UI as text. Only the HTTP status and a message
      key are shown.
    - **Lost answer.** A create whose answer is lost (timeout, dropped connection) is never retried
      blindly. Before any retry or rollback, the central lists the arrival environment's stacks
      (`GET /api/stacks` filtered by `EndpointID`). A stack with the expected name that is not the
      one recorded before the restore started is taken as created, and its id is recorded.
      Otherwise the create is tried once more. The rollback gate (point 28) does not depend on this:
      it confirms with the agent that nothing of the key runs on the arrival node.
    - **Name refused.** With one instance for both nodes, the origin's Portainer stack still exists
      under the same name, and must stay intact for a rollback. A refusal because the name is in use
      does not end the restore. The central switches to the agent route (reason
      `portainer_refused`): `restore.stack.check`, then `restore.stack.recreate` from the Docker
      description, as for every Portainer-made stack on the agent route (agent design owner
      question 2). The origin's Portainer stack is never renamed or deleted by the restore.
27. **Health after recreate.** The agent route waits for health inside `restore.stack.recreate`. The
    Portainer route sends `stack.start` with mode `CHECK` (start nothing, wait until every
    non-one-off container is up, stage 6 rule). Both use the stack's `health_timeout_s`.
28. **Mode 3 rollback gate.** The origin is started again only when all of these hold:
    - the origin was running before and was stopped by this restore (`origin_action = stopped`);
    - every arrival child has a final outcome (none `sent`, `running` or `unknown`);
    - an arrival `stack.stop` (purpose `relocate`, restart policy "no") for the expected key has
      succeeded. `STACK_UNKNOWN` counts as success: nothing of that key exists there.

    Until then the stack stays down and the critical alert goes out. If the arrival stop cannot be
    confirmed, the stack stays down on both nodes and the admin decides (page actions).
29. **When mode 3 switches anyway.** If the origin was not running (or unreachable), the switch
    happens as soon as the recreate created containers on the arrival node, even when they are not
    healthy. The stack now lives there, and there is nothing to roll back to. The operation ends
    `failed` (`not_healthy`) with the critical alert. If the origin was running, an unhealthy
    arrival triggers the rollback of point 28, mirroring the migration rule.
30. **Stack left on the origin (remnant).** After a successful mode 3, the origin's containers and
    volumes stay, stopped and with restart policy "no" when the origin was reachable. They are kept
    as a `remnant` claim and shown on the stack page with their node and names. They are removed by
    hand (or in Portainer). Removal by Ferryway comes with migration phase D. The claim is closed
    when an inventory of that node no longer shows the key. "Forget" (typed name) closes it at once.
    The agent prunes a `relocate` hold whose containers are all gone.
31. **An origin that comes back with the stack running (default adopted).** When a node
    that was unreachable during a mode 3 reconnects, its inventory may show the remnant key with
    running containers, or with a restart policy other than "no". The central then queues a
    standalone `stack.stop` (purpose `relocate`, policy "no", `requested_by = system`, `restore_id`
    set, audit `restore.remnant_stopped`) and shows a banner on the stack page. The alert for it is
    requested from stage 7 (integration point). Until stage 7 adds it, the audit row and the banner
    are the record. This operation is not a child, and the stage 6 re-check ("stack not on that
    node") would skip it, so it has its own re-check: an open `remnant` claim exists for that node
    and key, and the node is active and connected. It takes the node lock like any operation. The
    alternative (only alert, leave the remnant running) is left to the owner. While the central
    is held after a restore from the catalog (stage 11, Resolved 22) nothing is stopped: the
    claim may be one the old central closed after the catalog copy. The alert is raised with the
    variant `held` ("left running until an administrator confirms that the old central is off"),
    at most once an hour per claim; no audit row, `stopped_at` stays empty.

    **When that stop does not succeed** (fix of 22 Dec): failed, refused, never delivered, or its
    outcome unknown for an hour. The central raises `stack_running_on_two_nodes` (critical,
    lasting, one per stack and node left), also when the claim has no `restore_id`: the notice
    "it is being stopped again" alone would be false. It is closed by a later stop that succeeds,
    or by the alert worker once the node's last inventory shows nothing of the key running and
    every policy "no", or the claim is closed ("Forget" closes it as no longer monitored). The
    stop is tried again at the first inventory an hour after the failure. `stopped_at` is set
    only when a stop succeeded.

    **Completed on 22 Dec** (review of that fix):
    - The stop carries `keep_stopped` (field 7 of `StackStopParams`): whatever fails, is cancelled
      or is interrupted by an agent restart, the agent starts nothing again and keeps the hold
      `held`. Without it, a stop that failed half-way started the old copy again, as the stop of
      a restore's origin must. An agent that does not know the field ignores it (protocol 1,
      unknown fields): both images come from the same build.
    - A lost outcome ends the stop. Once the node's `Resync` does not hold a stop that the node
      had accepted, and an hour after its outcome became unknown, it fails with `outcome_lost`,
      raises the alert and gives the node back; before, it stayed `unknown` for ever and blocked
      every later stop. The next inventory asks again at once. Without such a `Resync` it stays
      unknown (the outcome may still arrive).
    - `BUSY` has a limit. An operation without a parent (this stop, the checks of a plan, "start
      anyway") that the agent refuses as `BUSY` for 30 minutes (`BUSY_LIMIT`, the time already
      allowed for the node's lock) fails with `node_busy`. For "start anyway" the alert reason is
      then `start_anyway_not_run`: nothing was started. Children of a running restore keep the
      deadlines of their step.
    - The alert worker also raises the alert, every minute, from the open claim, the last
      inventory and the last stop of that claim, in case the hook at the stop's end was lost. It
      does not when the central is held, when the stop was withdrawn (never sent: recovery hold,
      claim closed), or when an administrator closed the alert of that same stop.
    - The hour between two stops counts the stops of the same claim that reached the node (or
      found it busy the whole time). One never delivered does not count: the node is back.
    - Not detected: a stack removed from the node it left and created again there under the same
      name (`compose down`, `up`). The claim closes when the key disappears, and the new
      containers are a new stack (owner question).
32. **Central restart.** At start, a `restore` parent left `running` waits until its current child
    has a final outcome (Resync or admin close), then takes the failure path of that step with
    reason `central_restarted`. It never moves forward on its own after a restart. The failure path
    of each step (tables below) is safe whatever the child did. Holds on the agents keep the stacks
    in a known state meanwhile: an in-place hold restarts by itself after its idle timeout, and a
    relocate hold stays down. A restore that came with a restored catalog is not this central's:
    while the central is held (stage 11, Resolved 22) it ends `failed` `recovery_hold` with no
    forward or rollback step (see there); "start anyway" is offered for it.
33. **Step-up and typed name.**
    - Modes 1 and 3 ask for the typed stack name and the step-up code. Mode 1 is in the
      specification's list. Mode 3 stops a stack, moves it and may overwrite non-empty targets,
      like a migration, which is also in that list.
    - Mode 2 needs the admin role only.
    - The step-up code is spent, and `restore.start` audited, in the transaction that moves the
      parent to `waiting`. A start refused for any reason spends nothing (stage 6, point 25).
    - "Start the stack as it is" after a failure and "Forget" a remnant ask for the typed name. The
      first also asks for step-up.
    - The typed name travels in the body field `name`, as on every typed-name route (stage 3
      revoke and delete, stage 9, stage 12's shared check).
34. **Definitions stay on the central and the agent.** The central decrypts the copy's definition
    version only to plan (volume and network settings, image list, ports, Portainer body). It never
    sends Compose text to an agent: the agent reads the definition from the metadata snapshot. No
    definition text reaches a log, an audit row, an alert, the preflight answer or the UI. The
    preflight shows names, paths, image references, setting names and counts only.
35. **Expected key.** For a Compose project it is `compose:<project>`, with the project label from
    the copy's description. For a single container it is `container:<name>`. The agent's recreate
    result is authoritative: a different key returned at switch replaces the claim's key in the
    same transaction.
36. **The parent runs on the central and is excluded from stage 6 dispatch by its type.** The
    `restore` parent row carries `node_id` = the target node (so the Activity filters by node show
    it), but the per-node dispatcher never sends a `restore` row and the stage 6 startup rule
    (`sent`/`running` → `unknown`) skips it: point 32 applies instead. Stage 9's maintenance rows
    are central-side too and are excluded by their null `node_id`; the restore parent needs the
    type rule because its `node_id` is set.


### Implementation notes (track build, 12 Dec)

Points settled while building; none changes an owner decision.

37. **Merge contract over the web section.** The track adds three routes (`/restores`,
    `/stacks/:id/restore`, `/restores/:id`) and one menu entry. The remnant list, the
    reverse-proxy reminder and the claims are on the progress page; the stack page block, the
    per-copy "Restore" button and the Activity links are left to the integrator (the API
    `GET /stacks/{id}/claims` and the wizard's `?copy=` and `?plan=` parameters exist). Every
    string is under the `restore` namespace. The wizard creates the plan when the target is
    chosen; items are edited on the checks step (each change runs the checks again).
38. **Protocol details.** Added with the reserved numbers: `StackStopResult.stopped_at_unix_ms`,
    `StackStartResult.healthy_at_unix_ms` (downtime), `StackHoldState.running` (relocate
    containers found running), `RestoreItemResult.in_use_by_stack = 310`. Results of
    `stack.*` travel in `JournalEntry.restore_result` (an `OperationResult`). The central
    acknowledges every stored child result with `BackupResultAck` (generic "result stored").
    A released hold has no acknowledgement: it stays in every `Resync` for 24 h.
39. **Agent journal.** Restore and stack results and the holds use the stage 6 journal
    directory (entry kind = operation type; a hold is the `stack.stop` entry, state `held`
    until released, so the stage 6 prune never removes an active hold). The backup's recovery
    and `Resync` skip the other kinds. An operation left running by an agent restart ends
    `failed` ("interrupted"). The restore executor runs `stack.stop` and `stack.start` (one
    slot, one id store, one journal); the backup gets a `Held` hook to refuse a held stack.
40. **`restore.data.check` and missing volumes.** A volume target that does not exist yet
    (mode 1 "create", modes 2 and 3) is reported on its item (`VOLUME_MISSING`, treated as
    new and empty), not as a failure. Sources are still checked.
41. **`restore.stack.check` without writing.** Files that differ are compared in a service
    container that mounts only the existing roots read-only with the mount API (a missing
    source is never created); the project model is read from a copy of the files written to
    tmpfs mounts at the same paths. Files that differ fail the check only without
    `confirm_overwrite_files`, after the host-access rule.
42. **Admin close of an unknown child:** `POST /restores/{id}/children/{op}/close` (typed name,
    step-up), then the failure path of that step. The parent advances on every child result
    and on a 2 s sweep (the safety copy, a stage 6 backup, has no direct hook).
43. **Point 31 trigger.** The central stops a remnant again when an inventory of its node shows
    the key with a running container or a restart policy other than "no".
44. **Portainer create.** The arrival environment's stacks are listed before every create
    (not only after a lost answer): a stack with the expected name is adopted. A 409 switches
    to the agent route (`portainer_refused`); unreachable or timeout pauses in
    `waiting_portainer`. Cancelling while waiting goes to the rollback.
45. **Mode 2 volumes** are created with the local driver, no options and the two restore
    labels only (no bind-backed device, no Compose label).
46. **Recheck** refreshes the target's inventory only (the origin's state is the stop's own
    result).
47. **`GET /restores/targets`** takes `stack_id` and `mode` (the copy does not change
    eligibility in phase 1).
48. **Integrator note 10 (agent-written definition) is not built here.** It changes the stage 6
    backup (the definition written into the data snapshot by the agent at backup time) and is
    listed as open for the backup track.
49. **Alert hooks.** `Runtime.restore_alerts` (`restores/alerting.py`, default: log lines) with
    four synchronous hooks: `stack_not_restarted` (critical, lasting, key `stack:<id>`; reason
    `not_healthy`, `origin_not_healthy` or `rollback_blocked`, containers as
    `"<name>: <status>/<health>"`), `stack_restarted` (closes it), `operation_unknown`
    (warning, a child unknown for an hour), `stack_running_on_left_node` (high, instant, point
    31; requested from stage 7). Stage 7's functions are async: the adapter schedules them.
50. **Agent integrator notes.** Note 0 is answered by `stack.stop`/`stack.start`; notes 2 (results
    in the stage 6 journal), 5 (numbered logs through a `LogBook` of the restore executor) and
    6 (10 s stability window) are built. Note 10 stays open (point 48).
51. **Preflight checks of a plan** that wait for a busy node lock end after 30 minutes
    (`node_busy`); the plan then offers "Check again". Restores and their children are purged
    after 180 days (claims and node history stay).
52. **Portainer route preflight** lists the instance's stacks: a name taken on the arrival
    environment is red (`portainer_name_taken`), on another environment yellow, an instance
    that does not answer yellow. On `portainer_refused` the recreate runs on the description
    route directly (it repeats every check itself) instead of a `restore.stack.check` first.
53. **Undo plans.** A plan made by `POST /restores/{id}/undo` keeps its safety copy skipped
    whatever the start request says (the copy it restores is the safety copy), and its result
    keeps `undo_of`.
54. **Integrator note 10 stays open, on purpose.** An agent-written (or agent-signed) definition
    in the data snapshot does not close the gap of point 24 without a trust root outside the
    central: the central holds the repository password and issues the agents' certificates, so
    a compromised central can write or sign a data snapshot as well. It also changes the stage 6
    backup format. Left for the backup track with that analysis (owner question 4 of the agent
    design keeps its default: unsafe settings refused on every node).
55. **`./dev go-it-restore` runs alone.** Its bind fixtures live under the checkout's `.cache`,
    and every other `./dev` toolchain container mounts the whole checkout: a toolchain container
    running at the same time makes the agent's in-use rule refuse the bind targets (correctly).

### Review fixes (12 Dec)

56. **Cancel while `waiting_portainer`.** The run stays paused until `_portainer_wait` holds every
    lock of the run again (target, origin when reachable, repository), retried by the sweep; then
    the rollback as for "created nothing" with `cancelled`. The rollback's arrival `stack.stop`
    carries `rollback = true` and goes out although the parent is cancelled (like a start).
57. **Start anyway** (`POST /restores/{id}/start-anyway`) sends `stack.start{HELD,
    hold_operation_id}` (the stop that held the stack; the listed containers are the agent's
    fallback when the hold is gone), never `LISTED` alone, so a relocate hold is released. It
    applies after `rollback_blocked`, `hold_lost`, `not_healthy` (not after the switch),
    `data_failed`, `data_refused`, a start or origin restart not healthy (`healthy = false`,
    `origin_not_healthy`, also when the run ended `cancelled`) and a stop whose unknown outcome
    an administrator closed (`stop_unknown`: the hold id is that stop's id). In mode 3 the arrival node must be connected and send a new inventory within
    45 s (`arrival_unreachable` otherwise), which must show no running container of the
    expected or recreated key (`arrival_running`). Default adopted: refused while the arrival
    node is unreachable (the design's rule; whether an owner may override it is an owner
    question). After a create sent to Portainer (`portainer_create_sent`, decision of 1 Dec),
    Portainer is read first: refused (`portainer_deploying`) while the stack is still
    deploying, Portainer cannot be read, or a stack looked up by name is not found sooner than
    the deployment wait after the latest create (Portainer may not have stored it yet). A
    failed or absent stack lets the request go on; a deployed one too, and then the arrival
    inventory decides (the rollback may have stopped it there).
58. **Per-item overwrite (point 20).** `RestoreDataItem.overwrite_nonempty = 310` (proto, added).
    Mode 3 sends the operation's flag false and the item's flag true for the targets ticked at
    the start only; mode 1 keeps the operation's flag (the stack's own targets); an agent
    without the field refuses every non-empty target (`TARGET_NOT_EMPTY`), the safe side.
59. **Central restart.** Pending children of a step that moves forward (`volumes`, `images`,
    `stop`, `data`, `recreate`) end `failed` (`central_restarted`) at startup and are never sent;
    a pending start or rollback child still goes out.
60. **Remnants after the purge.** The purge clears `stack_key_claim.restore_id`; a remnant stop
    needs only the claim (its frame is built without the restore row). A remnant whose last stop
    failed less than an hour ago is neither stopped nor alerted again.
61. **Sweep.** Each open restore and each plan being checked advances in its own task; `close()`
    makes every wait end at once and awaits the tasks (a task still running after 10 s is
    cancelled, then awaited) before the database goes away.
62. **Smaller rules.** The recheck fails `preflight_stale` when the target's fresh inventory does
    not arrive. Checks carry a generation: an older run of the checks creates no child. A child
    for the origin goes out only while the origin is the stack's node (`origin_moved`). The
    rollback's arrival stop uses the key the recreate returned, even when it failed. The
    Portainer CHECK start on `STACK_UNKNOWN` counts as "created nothing". After the switch a
    definition read is requested on the arrival node. Networks are compared by driver, subnets,
    gateways and parent interface (the copy records the subnets Docker assigned too, so an
    external network created separately on each node is red until it matches). `close_child` checks that the operation belongs to the restore
    and audits in the closing transaction. Hold states are read under a row lock.
63. **Portainer adoption (changes point 44).** A stack with the expected name on the arrival
    environment is adopted only when this run already sent a create (`portainer_create_sent`, an
    answer may have been lost); otherwise it belongs to someone else and the agent route is used
    (`portainer_refused`). A create refused as a name conflict after such a create keeps the
    flag: the run waits by name (as below) and adopts the stack once listed; only a stack still
    absent after the deployment wait since the latest create sends the run to the agent route
    (the name is someone else's, on another environment); still unknown at the end of the wait
    blocks the run (`deploy_unknown`).
66. **Lookup by name after a lost create.** The time of the latest create is stored with the
    flag (`portainer_create_sent_at`). Looking a stack up by name (rollback's arrival stop,
    conflict, start anyway), "no such stack" counts only once the deployment wait has passed
    since that time, also across a central restart; before, it counts as still deploying.
67. **Partial write (decision of 11 Dec), when.** The data step records the targets a
    `restore.data` that did not succeed may have left partly written (`partial_write`), whatever
    ended it: a failure, a cancel or a central restart. With the agent's result, the items it
    began (`RestoreItemResult.write_started`, set just before restic runs for the item; a
    restic stopped mid-write reports no counts) or finished; an agent result listing no item
    wrote nothing. Without an agent result (closed by an administrator, lost), every target.
    A failure code of the checks (`m.DATA_CHECK_CODES`) is `data_refused` only while no item
    was begun. The alert's variant follows the stack: started again and healthy (default
    title), started again but not healthy (`unhealthy`), or not running before (`stopped`).
    One exception: a restore that came with a catalog copy and is closed by the recovery hold
    (`RestoreService._close_inherited`, stage 11 Resolved 22). When the node had accepted its
    in-place write (`step == "data"`, `data_written`), every target counts as possibly partly
    written and `restore_data_failed` is raised with variant `stopped`: no start follows,
    because the old central may still be running that restore. The restore page offers "start
    anyway", undo and retry. (Owner question: the decision of 11 Dec restarts the stack after
    a partial write; the default adopted keeps it stopped in this case.)
68. **Safety copy of a kept copy.** After a "keep" destination change the copy's repository is
    not the stack's current one, while the safety copy (stage 6, `parent_id` set) writes to
    `backup_storage.repository_for(stack)`, the current one, and goes ahead only under locks
    its parent holds. So `_begin` of an in-place restore with the safety copy also takes a
    SHARED lock on the current repository when it differs from `Restore.repository_id`; the
    current repository row is created then if missing. This also keeps a move from the current
    destination from starting during the restore. A plain destination change of the stack
    (`PUT`, keep or no copies) is refused with `restore_in_progress` while a restore operation
    of the stack is open or unknown; as a safeguard (a change that passed that check just
    before the restore operation existed), a safety copy whose parent does not hold the
    repository it resolves still fails at once (`destination_changed`, the restore ends
    `safety_copy_failed` before the stack is stopped) instead of waiting, since nothing would
    ever free that lock for it.
64. **Portainer route test is conservative.** Without a YAML parser, any value starting with
    `./`, `../` or `~/` (short or long volume syntax, quoted or not) and any `env_file`, `extends`,
    `include` or `build` key, also as the first key of a list item, sends the copy to the agent
    route.
65. **Not done: the `safety_copy` downtime-estimate yellow.** Stage 6 estimates only a first copy
    and has no size read of volumes and binds (`included_bytes` is null), and the safety copy is
    never a first copy. Left until stage 6 offers an estimate.

## Concepts

| Mode | `mode` value | Target node | Stack touched | Identity | Specification row |
| --- | --- | --- | --- | --- | --- |
| In place | `in_place` | the stack's node | stopped, written, restarted | unchanged | "Sul posto" |
| Into new volumes | `new_volumes` | any connected node, the stack's node included | never | unchanged | "In volumi nuovi" |
| Full stack on another node | `full_stack` | a connected node other than the stack's node | the origin is stopped when reachable; the stack is recreated on the arrival node | moves to the arrival node | "Stack completo su un altro nodo" |

A **restore plan** is the `restore` row while the wizard is open (`draft`): mode, copy, target,
items, names, options, preflight results. **Starting** it creates the parent operation. The row
then follows the parent until it is final, and it is kept (180 days, like operations) as the
history of that restore.

## Operation and lock model

### States

The parent uses the stage 6 states (`waiting`, `sent` is not used, `running`, `succeeded`,
`failed`, `cancelled`, `skipped`). It is never `unknown` itself, because no agent runs it. Its
children may be. One sub-state is kept on the restore row (`phase`) and shown on the page:
`waiting_portainer`.

| Restore row `state` | Meaning |
| --- | --- |
| `draft` | wizard open; preflight children may run; no lock |
| `checking` | preflight running |
| `ready` | preflight finished, results valid for 30 minutes |
| `started` | parent created; from here the row mirrors the parent's state |
| `discarded` | draft cancelled or expired (24 h without a start) |

### Parent steps (`operation_step`)

| Step | Mode 1 | Mode 2 | Mode 3 |
| --- | --- | --- | --- |
| `recheck` | yes | yes | yes |
| `safety_copy` | yes, unless skipped | – | – |
| `volumes` | only missing volumes chosen for creation | new volumes | volumes and networks on arrival |
| `images` | – | – | `restore.images.check` pull |
| `stop` | `stack.stop` in_place | – | origin `stack.stop` relocate, when reachable |
| `data` | `restore.data` | `restore.data` | `restore.data` |
| `recreate` | – | – | Portainer API or `restore.stack.recreate` |
| `start` | `stack.start` HELD | – | – |
| `health` | inside `start` | – | inside recreate, or `stack.start` CHECK |
| `switch` | – | – | identity switch |
| `rollback` | – | – | only on the failure path |
| `close` | yes | yes | yes |

`recheck` reruns the fast checks on the central (fresh inventory not older than 3 minutes, copy,
repository, node states, claims) right after the locks are taken. A difference that turns a check
red fails the parent with nothing changed (`recheck`). A difference that would need a new answer
from the user (a new non-empty target, a new warning) fails it with `preflight_stale` (point 15).

### Child operations

| Type | Node | Grant | Default timeout | Used in |
| --- | --- | --- | --- | --- |
| `inventory` (stage 4) | target, origin | – | fast read | preflight, recheck, close |
| `restore.data.check` (new) | target | read | 10 min | preflight |
| `restore.stack.check` (new) | arrival | read | 30 min | preflight, mode 3 agent route |
| `restore.images.check` | arrival | read | 30 min | preflight, mode 3 |
| `backup` (stage 6, `copy_kind = pre_restore`) | the stack's node | write | stage 6 | mode 1 |
| `restore.volume.create` | target | – | 2 min | modes 1 (missing volumes), 2, 3 |
| `restore.network.create` | arrival | – | 2 min | mode 3 |
| `stack.stop` (new) | stack's node, origin, or arrival (rollback, remnant) | – | 10 min | modes 1, 3 |
| `restore.data` | target | read | 24 h | all |
| `restore.stack.recreate` | arrival | read | 60 min | mode 3, agent route |
| `stack.start` (new) | stack's node, origin (rollback), arrival (CHECK) | – | health timeout + 5 min | modes 1, 3 |
| `restore.restart_policy` | – | – | 2 min | not sent by the central in phase 1: `stack.stop` and `stack.start` carry the policy changes; kept for migration |

The delivery deadline is send + 5 minutes for every child (stage 6). A `BUSY` answer requeues the
child after 30 s, as in stage 6. With the parent holding the node lock, that only happens when the
agent's own slot is still busy with the previous child's cleanup.

## New agent operations: `stack.stop` and `stack.start`

These specify the specification's fixed operation "Ferma stack, avvia stack" as standalone
operations. They are long operations: they take the agent's single long-operation slot and are
journaled. They reuse the stage 6 machinery:

- stop order;
- `stopped_by_agent`;
- the journal writes and their order;
- the start order with dependency waits;
- the health rule (10 s stability window);
- the restart retries (stage 6 agent points 14–16).

Restart policies are handled through the code and the record of the stage 10 agent design, point 18.

### Protocol (`channel.proto`, additions only)

Field numbers 310–319 and message names prefixed `Stack` are reserved for these operations, so
they merge cleanly with the `restore.*` fields 300–305.

```proto
// Operation.typed_params:        StackStopParams stack_stop = 310; StackStartParams stack_start = 311;
//                                RestoreDataParams restore_data_check = 312;           // restore.data.check
//                                RestoreStackRecreateParams restore_stack_check = 313; // restore.stack.check
// OperationResult.typed_result:  StackStopResult stack_stop = 310; StackStartResult stack_start = 311;
//                                RestoreDataResult restore_data_check = 312;
//                                RestoreStackRecreateResult restore_stack_check = 313;
// JournalEntry:                  StackHoldState stack_hold = 310;

enum StackHoldPurpose {
  STACK_HOLD_PURPOSE_UNSPECIFIED = 0;
  STACK_HOLD_PURPOSE_RESTORE_IN_PLACE = 1;  // guaranteed restart: idle timeout, agent restart
  STACK_HOLD_PURPOSE_RELOCATE = 2;          // never restarts by itself
}

enum StackFailure {
  STACK_FAILURE_UNSPECIFIED = 0;
  STACK_FAILURE_NONE = 1;
  STACK_FAILURE_STACK_UNKNOWN = 2;    // no container of that key on the node
  STACK_FAILURE_DOCKER = 3;
  STACK_FAILURE_JOURNAL = 4;          // journal not written: nothing stopped
  STACK_FAILURE_STOP = 5;             // a stop failed: what was stopped is started again
  STACK_FAILURE_POLICY = 6;           // restart policy not changed: nothing stopped
  STACK_FAILURE_START = 7;
  STACK_FAILURE_NOT_HEALTHY = 8;
  STACK_FAILURE_HOLD_NOT_FOUND = 9;   // HELD start with an unknown hold id (and no LISTED fallback)
  STACK_FAILURE_HELD = 10;            // another hold already holds this stack
  STACK_FAILURE_CANCELLED = 11;
}

message StackStopParams {
  string stack_key = 1;               // InvStack.key
  string stack_id = 2;                // central stack UUID (journal and logs only)
  StackHoldPurpose purpose = 3;
  bool set_restart_policy_no = 4;     // SET_NO before the first stop, previous policies journaled
  uint32 hold_idle_timeout_s = 5;     // RESTORE_IN_PLACE: 0 = 3600; ignored for RELOCATE
  uint32 timeout_s = 6;               // stop phase: 0 = 600
}

message StackStopResult {
  StackFailure failure = 1;
  repeated string stopped = 2;                          // stopped by this operation
  repeated string already_stopped = 3;
  repeated RestoreContainerPolicy previous_policies = 4;  // before SET_NO
  bool held = 5;                                        // a hold exists: hold_operation_id, else this operation id
  repeated RestoreContainerState containers = 6;        // state at the end
  string hold_operation_id = 8;                         // the hold the stack is under (rule 1)
}

enum StackStartMode {
  STACK_START_MODE_UNSPECIFIED = 0;
  STACK_START_MODE_HELD = 1;          // start the containers the hold stopped; release the hold
  STACK_START_MODE_CHECK = 2;         // start nothing; wait until every non-one-off container is up
  STACK_START_MODE_LISTED = 3;        // start the listed containers (fallback when the hold is gone)
}

message StackStartParams {
  string stack_key = 1;
  StackStartMode mode = 2;
  string hold_operation_id = 3;       // HELD: the stack.stop operation id
  bool restore_restart_policy = 4;    // put back the journaled policies before starting
  repeated RestoreContainerPolicy policies = 5;  // fallback when the agent's record is gone
  repeated string containers = 6;     // LISTED; also the HELD fallback when the hold is not found
  uint32 health_timeout_s = 7;        // 0 = 300
}

message StackStartResult {
  StackFailure failure = 1;
  repeated string started = 2;
  repeated string already_running = 3;
  repeated string missing = 4;
  bool policies_restored = 5;
  bool hold_released = 6;
  bool healthy = 7;
  repeated RestoreContainerState containers = 8;
}

message StackHoldState {               // Resync, for every hold not yet released and reported
  string hold_operation_id = 1;
  string stack_key = 2;
  StackHoldPurpose purpose = 3;
  string state = 4;                   // stopping | held | starting | released
  string released_by = 5;             // start | idle_timeout | agent_start | pruned
  int64 released_at_unix_ms = 6;
  bool healthy = 7;                   // after a release by the agent itself
}
```

### Agent rules

1. **Admission.** The stage 6 order applies: id, DUPLICATE, EXPIRED, BUSY, then parameters.
   - An unknown `stack_key` on `stack.stop` is `STACK_UNKNOWN`. It is a successful "nothing to
     stop" when `purpose = RELOCATE` and `set_restart_policy_no` finds no container: the rollback
     gate and remnants rely on that.
   - A stack with an active hold of another id fails `HELD`, except a `RELOCATE` stop of a stack
     under a `RELOCATE` hold (fix of 22 Dec). The stack was started again on a node it left
     (`docker start`, a redeploy), and answering `HELD` left it running on two nodes. The agent
     stops what runs under the first hold (`restop.go`):
     - the policies the first stop saved stay; containers the hold does not know join it; one
       created again is known by its name; every policy is set to "no";
     - the merged hold is written before the first change and stays `held`: an agent or node
       restart in the middle starts nothing, and the operation ends failed (`interrupted`);
     - nothing is started again on an error or a cancel, and one container that cannot be stopped
       does not keep the others running (`STOP`, with the names);
     - the result has `held` and `hold_operation_id`, the first hold's id: a later `stack.start`
       must name that one.
   - A `backup` of a held stack is refused `INVALID` (`stack_held`): a backup would start it again.
2. **Stop.**
   - The journal entry `/state/journal/<id>.json` (kind `stack.hold`, state `stopping`) is written
     before anything changes. It lists the containers with `was_running`, `stopped_by_agent` and
     the previous restart policy.
   - `set_restart_policy_no` is applied before the first stop, through the restore-policies record.
   - Then the stage 6 stop order runs.
   - A stop error starts again what was stopped, puts the policies back, releases the hold and
     fails `STOP` (not for a stop under an earlier `RELOCATE` hold, rule 1).
   - The state becomes `held` once all running containers are stopped. With nothing running, the
     hold is still created: it carries the policies and blocks backups.
3. **Hold idle timeout (`RESTORE_IN_PLACE`).** The timer runs only while the agent's long-operation
   slot is free. It restarts from zero when a long operation ends. While a `restore.data` writes,
   the hold never expires. At expiry the agent:
   - puts back the policies;
   - starts the `stopped_by_agent` containers in order;
   - waits for health;
   - marks the hold `released` (`idle_timeout`);
   - reports it in the next `Resync` and as a log line of the stop operation.
4. **Agent start (journal recovery, before the channel opens).**
   - A `RESTORE_IN_PLACE` hold is released at once (`agent_start`), the same way as at expiry
     (guaranteed restart: agent or node restarted).
   - A `RELOCATE` hold stays held. Its containers have policy "no", so Docker did not start them.
   - A `RELOCATE` stop the restart cut is finished, not undone (phase 2, `phase2-agent-design.md`,
     "Open points closed", 3): the policies still to set, then the containers still running. Its
     result is a normal held stop. If the Engine refuses, the operation stays without a result and
     the agent tries again. A `RESTORE_IN_PLACE` stop is undone, as before.
   - A container of a `RELOCATE` hold found running (started by hand) is left alone and reported
     in `StackHoldState`. The central applies point 31.
5. **Start.**
   - `HELD` reads the hold, puts back the policies when asked (journal first, `policies` as the
     fallback), and starts only the `stopped_by_agent` containers, in stage 6 order. It then waits
     for health on every non-one-off container of the stack and releases the hold.
   - A hold that is gone (pruned: every container was created again) while a later `RELOCATE`
     stop holds the key: that hold is used and released, so it does not outlive the start.
   - A missing hold with `containers` given behaves as `LISTED`. Without them it fails
     `HOLD_NOT_FOUND` and starts nothing.
   - `CHECK` changes nothing and waits for health.
   - A start whose containers came up but are not healthy ends `NOT_HEALTHY`, with the hold
     released.
6. **Cancel.**
   - During the stop phase: start again what was stopped, put back the policies, release the hold,
     result `CANCELLED`.
   - During a start: the start goes on to the end. The outcome is `CANCELLED`, and health is still
     reported.
7. **Results** are journaled and resent until acknowledged, as in stage 6. They reach the central
   in `Resync` after a lost connection.
8. **Pruning.** A released hold entry is pruned with the stage 6 rule (reported and older than 7
   days). A `RELOCATE` hold whose containers are all gone is released (`pruned`) at agent start and
   once a day.

### Requested additions to the agent design

The central needs four agent additions. Each one has a defined fallback when the agent is older.

| Addition | Why | Central behaviour without it |
| --- | --- | --- |
| `restore.data.check` (type; params and result as `restore.data`) | non-empty targets, sources, in-use and path refusals before any node changes; running containers of the given stack are reported as `in_use_by_stack`, not failed | preflight check "not available" (yellow); refusals surface in `restore.data`, which fails before writing |
| `restore.stack.check` (type; params and result as `restore.stack.recreate`) | `files_differ`, `stack_exists`, `unsafe_setting`, images, before the origin stops. The Compose host-access check runs on a temporary copy of the files in the service container's tmpfs, so nothing is written on the host | "not available" (yellow), with a stronger warning in mode 3 that a refusal will roll the origin back |
| `RestoreItemKind.BIND_TO_VOLUME = 3` (`/data/binds<source>` into volume `target`) | mode 2 for bind folders | the check answers `INVALID` (the agent must reject unknown item kinds); bind folders cannot be picked in mode 2 |
| `StackHoldState` in `Resync` | hold releases by the agent (idle, agent start) and relocate holds found running | the central learns about them only from the next inventory |

## Preflight

`POST /restores` creates the plan and starts the checks. Each check has an id, a level (`red`
blocks the start, `yellow` needs an explicit acceptance, `green` is informational), a message key
and safe parameters (names, paths, counts, setting names).

| Check id | Modes | Source | Red when | Yellow when |
| --- | --- | --- | --- | --- |
| `role` | all | session | not an administrator (also enforced by the API) | – |
| `copy` | all | catalog | copy gone; `meta_pending` in mode 3 | incomplete copy (unreadable count) |
| `repository` | all | catalog | status `missing`, `password_mismatch`, `unreachable` | `check_failed` (integrity check failed: copies may be damaged) |
| `stack_busy` | all | operations | another restore of the stack is open; a backup of the stack is `unknown` | a backup of the stack is waiting (it will be skipped) |
| `target_node` | all | nodes | not connected, revoked, or the agent lacks a needed operation type (`UNKNOWN_TYPE` seen, or protocol too old) | agent outdated |
| `origin` | 3 | nodes, inventory | – | unreachable (the stack cannot be stopped there; it must not be started there again) |
| `origin_running` | 3 | inventory | – | reachable and running: it will be stopped, restart policy "no"; data written since the copy is not carried over |
| `items` | all | manifest, inventory | nothing selected | a copied volume missing on the node (mode 1: will be created) |
| `outside_users` | 1, 3 | inventory | a target volume or bind folder used by a container outside the stack (specification) | – |
| `names` | 3 | inventory, claims | a stack, container or claim with the expected key or a described container name exists on the arrival node; a `missing` stack with that key exists there (delete it first, stage 4) | – |
| `new_names` | 2 | inventory | a chosen volume name exists, is invalid, or is used twice | – |
| `targets` | 1, 2, 3 | `restore.data.check` | `system_path`, `unsupported_path`, `source_missing`, `used_outside_stack`, `volume_not_local`, `target_outside_stack`, `in_use` by a container outside the stack | non-empty targets in mode 3 (each must be ticked) |
| `images` | 3 | `restore.images.check` (pull) | `unavailable` | `differs_from_copy` |
| `recreate` | 3 | `restore.stack.check`, Portainer | `unsafe_setting`; `stack_exists`; a Portainer stack with that name on the arrival environment | `files_differ` (tick or switch route); Portainer route not possible (reason, agent route used); Portainer unreachable (creation will wait) |
| `networks` | 3 | inventory | a network with the same name and other settings (driver, subnet, gateway, parent interface) | a network with the same settings but other labels |
| `ports` | 3 | inventory | – | a published port already published on the arrival node |
| `architecture` | 3 | nodes | – | different from the copy's node |
| `safety_copy` | 1 | stack, inventory | the stage 6 backup cannot take the stack (no container of the key, or a volume mounted by no container): start only with the explicit skip | the estimate (stage 6) is over the downtime limit |

The checks run as children with `restore_id` set and no parent: the plan is not started yet, so
they take their own locks like any operation: the node lock, plus the shared repository lock for
the checks that read the repository (`restore.data.check`, `restore.images.check`,
`restore.stack.check`). Arrival and origin checks run in parallel, and
agent checks on one node run in sequence. Results are valid for 30 minutes. `start` refuses
stale results (`preflight_stale`), and the page offers "Check again". Changing items, names,
target or route (`PATCH`) runs the affected checks again.

## Mode 1 – in place

Sequence after `start`:

1. **Locks and recheck.** Stack's node and repository. A waiting backup of the stack ends
   `skipped`.
2. **Safety copy** (unless skipped): a `backup` child with `copy_kind = pre_restore`, the stack's
   include list, its downtime limit and health timeout (stage 6, unchanged). The copy row gets
   `restore_id`. If it fails, the parent fails (`safety_copy_failed`). The stage 6 backup has
   already restarted the stack, and nothing was written.
3. **Missing volumes** (only those the user chose to create): `restore.volume.create` with name,
   driver, options and Compose labels from the copy's description. A `conflict` fails the parent
   (`volume_conflict`). The stack is running, so nothing needs undoing.
4. **Stop:** `stack.stop{purpose = RESTORE_IN_PLACE, set_restart_policy_no = true,
   hold_idle_timeout_s = 3600}`. The previous policies from the result are stored on the restore
   row.
5. **Write:** `restore.data{stack_key, items, overwrite_nonempty = true}`. `data_written` is set on
   the restore row when the child is accepted (or its result arrives without the accepted frame):
   from then on, the volumes may be partly written. Which targets were (point 67) decides the
   partial-write alert.
6. **Start:** `stack.start{HELD, hold_operation_id, restore_restart_policy = true, policies =
   stored, containers = the containers running at the stop, health_timeout_s}`. This step runs
   whatever step 5 returned (point 10).
7. **Close:** outcome, durations, downtime (`healthy_at − first stop of step 4`), items with their
   restic counts. An inventory is requested. If the stack is healthy, `alerts.stack_restarted`
   closes an open `stack_not_restarted` alert.

| Failure (mode 1) | Behaviour | Outcome |
| --- | --- | --- |
| Recheck red | nothing changed | `failed` (`recheck`) |
| Safety copy failed or cancelled | stage 6 restarted the stack; nothing written | `failed` (`safety_copy_failed`) |
| `stack.stop` failed (`STOP`, `POLICY`, `JOURNAL`) | the agent started again what it stopped and put back the policies | `failed` (`stop_failed`) |
| `restore.data` refused before writing (any check failure) | step 6 starts the stack; volumes intact | `failed` (`data_refused`, failure code) |
| `restore.data` failed while writing (`restic`, `helper`, `timed_out`, `cancelled`) | step 6 starts the stack; page offers "Restore the safety copy" (a new mode 1 plan on the `pre_restore` copy with the safety copy skipped, since this copy is the safety) and "Retry" | `failed` (`data_failed`) |
| `stack.start` not healthy | critical `stack_not_restarted` (container name and last state) | `failed` (`not_healthy`), or the data failure when both happened |
| A child `unknown` | parent waits; the hold keeps the stack stopped; if the node is gone longer than the hold idle timeout plus the agent's restart, the agent restarts the stack by itself | resolved by Resync or admin close, then the failure path of that step |
| Hold released by the agent (`idle_timeout`, `agent_start`) before step 6 | no more writes; step 6 is sent as a `CHECK` start (nothing to start, health reported) | `failed` (`hold_lost`), plus the data outcome if any |

## Mode 2 – into new volumes

1. **Locks and recheck.** Target node and repository. The stack's own node is not locked unless it
   is the target, and the stack is never touched.
2. **Volumes:** `restore.volume.create{name = chosen, driver and options of the source volume
   (local only; network volumes cannot be targets), labels = {io.ferryway.restored-from: <copy id>,
   io.ferryway.restore: <restore id>}}`. `existed` or `conflict` fails the parent
   (`target_exists`) before anything is written.
3. **Write:** `restore.data{stack_key = "", items (VOLUME, or BIND_TO_VOLUME for bind folders),
   overwrite_nonempty = false}`.
4. **Close:** the page lists node, volume names and counts, and tells how to reach the files
   (mount the volume in a container of the user's choice). Ferryway never deletes these volumes.
   They show on the node page as unattached volumes with their restore label.

Failure at step 3 leaves the volumes created in step 2 (empty or partly written). The page lists
them for removal by hand and says they are not used by anything.

## Mode 3 – full stack on another node

Sequence after `start`. Gates are in bold.

1. **Locks and recheck.** Arrival node, origin node (when reachable), repository. A `reserved`
   claim is written for the expected key on the arrival node (point 13). Waiting backups of the
   stack end `skipped`.
2. **Arrival preparation** (the origin is untouched):
   - `restore.network.create` for each network the recreate needs. For the Compose route and the
     Portainer route, that is the external networks of the definition. For the description route it
     is every network the containers join except the predefined ones; project networks keep their
     Compose labels (agent design R2).
   - `restore.volume.create` for each volume of the copy, with name, driver, options and Compose
     labels. Network volumes get their saved driver options and no data.
   - `restore.images.check{pull = true}` again; preflight pulls make it quick.
   - A failure here fails the parent (`arrival_prepare_failed`). Created networks and volumes stay,
     listed for the next attempt or for removal by hand. The origin keeps running.
3. **Origin stop**, only when the origin is reachable: `stack.stop{purpose = RELOCATE,
   set_restart_policy_no = true}`. The previous policies are stored and `origin_action` is set to
   `stopped` (it was running) or `already_stopped`.
   - On a Portainer node this is still the agent's stop. Portainer's own stop removes the containers
     (stage 0 evidence C5), and the origin must stay intact for a rollback.
   - With the origin unreachable, `origin_action = unreachable`, and the page carries the warning
     that the stack must not be started there again. The central refuses any start of the stack
     on a node that is not its current node (specification, single node guarantee).
   - A failure (`STOP`, `POLICY`, `JOURNAL`) fails the parent: the agent already started again
     what it stopped.
4. **Write:** `restore.data{stack_key = "", items (VOLUME and BIND), overwrite_nonempty = false}`,
   each ticked target with its own `RestoreDataItem.overwrite_nonempty = true` (point 58).
5. **Recreate:**
   - Portainer route: the central creates the Portainer stack (point 26), then sends
     `stack.start{CHECK, stack_key = expected key}`.
   - Agent route: `restore.stack.recreate{source, confirm_overwrite_files as ticked, pull = true,
     health_timeout_s}`.
6. **Switch** (point 14). **Only after step 5 shows the stack's containers exist on the arrival
   node, and either they are healthy or the origin was not running (point 29).**
7. **Close:** inventories of both nodes, a definition read on the arrival node, the remnant claim
   on the origin, and a reminder to update the reverse proxy if one pointed at the old node (old and
   new node names, the published ports).

| Failure (mode 3) | Behaviour | Outcome |
| --- | --- | --- |
| Before step 3 | origin untouched; arrival objects listed | `failed` (`arrival_prepare_failed`, `recheck`) |
| Step 3 failed | origin restarted by the agent | `failed` (`origin_stop_failed`) |
| Step 4 failed (refused or while writing) | **rollback**: no recreate; origin `stack.start{HELD, restore policies}` when `origin_action = stopped` (no arrival containers exist, so the gate of point 28 holds without an arrival stop); `already_stopped`: put back the policies only | `failed` (`data_failed`) |
| Step 5 created nothing (`stack_exists`, `image_unavailable`, `files_differ`, `unsafe_setting`, `compose` with no container, a Portainer refusal other than the name) | rollback as above, after an arrival `stack.stop{RELOCATE}` for the expected key confirms that nothing runs there | `failed` (`recreate_failed`) |
| Step 5 created containers, not healthy, origin was running | **rollback**: arrival `stack.stop{RELOCATE, policy no}`; **only after it succeeds**, origin `stack.start{HELD}`; the arrival claim becomes a `remnant`; the Portainer stack created on the arrival node stays (stopped) and is listed | `failed` (`not_healthy_rolled_back`) |
| Step 5 created containers, not healthy, origin not running or unreachable | switch (point 29); critical `stack_not_restarted` | `failed` (`not_healthy`) |
| Portainer unreachable at step 5 | `waiting_portainer` (point 25); locks released; origin held | after 24 h: rollback as for "created nothing" |
| Arrival rollback stop failed or `unknown` | origin **not** started; critical `stack_not_restarted`; page actions: "Retry the stop on the arrival node", "Start on the original node anyway" (typed name, step-up, only after the arrival node shows no running container of the key in a fresh inventory) | `failed` (`rollback_blocked`) |
| Origin restart after rollback not healthy | critical `stack_not_restarted` | `failed` (the first failure), detail adds `origin_not_healthy` |
| A child `unknown` | parent waits; holds keep the origin down | resolved by Resync or admin close, then the failure path above |

### Portainer route

Used when the arrival node has `portainer_match = matched` and its instance answered its last test,
and the copy's definition can be expressed as a Portainer string stack:

- **The copy has a Portainer part:** its `StackFileContent` and `Env`. `AdditionalFiles` must be
  empty, otherwise the agent route is used (reason `portainer_additional_files`).
- **The copy has complete Compose files** (`compose_files` source, no `missing_files`): exactly one
  Compose file, no `env_file:`, `extends:` or `include:` entries, no relative bind sources (`./`,
  `../`), and no `build:`. The `.env` of the working directory becomes `env`. Otherwise the agent
  route is used (reason `portainer_not_expressible`). Relative paths and extra files would resolve
  inside Portainer's own project folder, not at the paths the copy restored.
- **A single container (`kind = container`)** always takes the agent description route. A
  Portainer stack would turn it into a Compose project.

The Portainer stack name is the Compose project name (lower case, Portainer's rule). The preflight
lists the instance's stacks (`GET /api/stacks`). A name taken on the arrival environment is red. A
name taken on another environment of the same instance (the usual case with one Portainer for
every node) is yellow: if Portainer refuses it, the agent recreates the stack instead (point 26,
"Name refused"). Whether Portainer refuses it is still to be tested (open point 2), and the design
works either way.

### Stack identity across nodes

- `stack_key_claim` keeps the old key on the origin and the reserved key on the arrival node, so
  inventory processing does not create a second `Stack`. Processing a claimed key:
  - `reserved`: the containers are not attached to any stack and are shown on the restore page;
  - `remnant`: they are shown on the stack page as "left on node X".
  - In both cases no `Stack` row is created or changed.
- The stage 4 unique index `(node_id, key)` among non-deleted stacks holds through the switch. The
  preflight check `names` refuses an arrival node with a `missing` stack of the same key.
- Copies made on the old node keep their `fw-node` tag and host. Stage 6 finds the parent by the
  `fw-stack` tag and passes `--parent`, so the next backup on the new node is incremental.
- Stage 11's catalog copy includes `restore`, `stack_key_claim` and `stack_node_history`. The switch
  counts as a configuration change, so the catalog copy is refreshed a few minutes later.

## Cancel

`POST /restores/{id}/cancel` (admin):

| When | Effect |
| --- | --- |
| `draft` / `checking` / `ready` | running checks are cancelled (stage 6 cancel); the plan is `discarded` |
| Parent `waiting` | `cancelled` at once |
| Mode 1, safety copy | stage 6 cancel of the backup; parent `cancelled` after its result; nothing written |
| Mode 1, stop or write | cancel sent to the child; then step 6 (start) runs as on any failure; a write the cancel stopped partway raises `restore_data_failed` (point 67) |
| Mode 1, start | not cancellable (the start finishes) |
| Mode 2 | cancel sent to the running child; volumes created so far are listed |
| Mode 3, before step 3 | cancel the child; origin untouched |
| Mode 3, steps 3–5 | cancel the child, then the rollback row that matches the state (gates apply) |
| Mode 3, `waiting_portainer` | rollback as for "created nothing" (the rollback waits for a create that may have reached Portainer first) |
| Mode 3, create sent to Portainer | not cancellable (`not_cancellable`); a cancel recorded before the create stops it |
| Mode 3, after the switch | not cancellable |

## Data model (new and changed)

Migrations via `./dev py-migration`. Every row below expires with its parent operation (180 days,
specification), except claims and node history.

- **`restore`:**
  - Plan fields: id (uuid7), state (`draft` | `checking` | `ready` | `started` | `discarded`),
    mode, stack_id, copy_id, data_snapshot_id, meta_snapshot_id, source_node_id (the stack's node
    when the plan was made), target_node_id, operation_id (parent, null until start), created_by,
    created_at, expires_at (draft: 24 h).
  - Choices: items (JSON list: `kind`, `source`, `target`, `create`, `overwrite_confirmed`),
    recreate_route (`portainer` | `agent_compose` | `agent_description` | null) and its reason,
    confirm_overwrite_files, skip_safety_copy, accepted_warnings (check ids).
  - Preflight: preflight (JSON: checks with level, key, safe params, checked_at), preflight_at.
  - Run fields: phase (`waiting_portainer` | null), safety_copy_id,
    stop_operation_id (the hold id), origin_action (`stopped` | `already_stopped` | `unreachable` |
    null), previous_policies (JSON per node; container and policy names only), data_written,
    portainer_stack_id_created, recreated_key, switched_at, downtime_ms, failure_reason, result
    (safe summary: per-item restic counts, health states).
  - Never stored: definition text, environment values, passwords.
- **`operations`:** add `parent_id` (nullable, the parent operation) and `restore_id` (nullable,
  groups preflight and execution children). Type `restore` is new. The partial unique index of
  stage 6 is unchanged. A second partial unique index allows one open `restore` operation per
  stack.
- **`stack_key_claim`:** id, node_id, key, stack_id, kind (`reserved` | `remnant`), restore_id,
  origin_unreachable (bool), created_at, closed_at, closed_reason (`switched` | `gone` |
  `forgotten` | `rolled_back`). Unique `(node_id, key)` among open claims.
- **`stack_node_history`:** id, stack_id, from_node_id, to_node_id, at, operation_id, reason
  (`restore`; `migration` later).
- **`backup_copy`:** add `restore_id` (nullable) for `pre_restore` copies. The kind already exists
  (stage 6, retention module).
- **`stack`:** unchanged columns. `node_id`, `key`, `portainer_instance_id` and
  `portainer_stack_id` change at the switch.

## API (`/api/v1`)

| Method and path | Role | Notes |
| --- | --- | --- |
| `GET /restores?stack_id=&state=&cursor=` | all | list: mode, stack, copy date, target, state, outcome |
| `GET /restores/{id}` | all | plan, checks, steps, children (ids, types, states), result; observers get the same safe fields |
| `GET /restores/targets?stack_id=&copy_id=&mode=` | admin | nodes with eligibility: connected, agent supports, Portainer linked, architecture |
| `POST /restores` | admin | `{stack_id, copy_id, mode, target_node_id, items?, names?, create_missing_volumes?, route?}` → 201 `{restore_id}`; checks start |
| `PATCH /restores/{id}` | admin | change items, names, route, ticks; affected checks run again; only in `draft`/`ready` |
| `POST /restores/{id}/check` | admin | run every check again |
| `POST /restores/{id}/start` | admin; step-up and the typed stack name for modes 1 and 3 | `{name, skip_safety_copy, confirm_nonempty: [targets], confirm_overwrite_files, accept_warnings: [check ids]}` → 202 `{operation_id}`; 409 `preflight_stale`, `restore_in_progress`, `outcome_unknown`, `checks_red`, `unconfirmed` |
| `POST /restores/{id}/cancel` | admin | rules under "Cancel" |
| `POST /restores/{id}/portainer-retry` | admin | `waiting_portainer` only |
| `POST /restores/{id}/route` | admin | `{route: agent}` from `waiting_portainer`; runs `restore.stack.check` first |
| `POST /restores/{id}/start-anyway` | admin, step-up, typed name | after a failure that left the stack stopped (`rollback_blocked`, `hold_lost` with the stack down); a `stack.start{LISTED}` on the stack's current node only |
| `POST /restores/{id}/retry` | admin | a new plan with the same choices → 201 `{restore_id}` |
| `POST /restores/{id}/undo` | admin | mode 1 failures with a safety copy: a new mode 1 plan on the `pre_restore` copy, safety copy skipped → 201 `{restore_id}` |
| `GET /stacks/{id}/claims` | all | remnants and reservations of the stack |
| `POST /stacks/{id}/claims/{claim_id}/forget` | admin, typed name | closes a remnant claim (`forgotten`) |

Errors follow stage 2: a message key and safe parameters, never server text. Every action is
audited:

- `restore.plan`, `restore.start` (mode, copy, target, `skip_safety_copy`), `restore.cancel`;
- `restore.portainer_retry`, `restore.route`, `restore.start_anyway`;
- `stack.node_change`, `restore.remnant_stopped`, `restore.claim_forget`.

Audit rows hold ids and names only.

## Web UI (en + it)

- **Entry points:**
  - "Restore" on the stack page (copies tab: per copy, and a main button using the newest complete
    copy);
  - the Restore page in the menu (pick a stack first). It also lists stacks whose node is
    unreachable, revoked or deleted, with a "node lost" badge, because mode 3 exists for them.
  - Observers see the restores list and progress pages only. Buttons are hidden and the API refuses.
- **Wizard** (`/stacks/:id/restore`, large screen; the specification's "copia, modo,
  destinazione, conferma"):
  1. **Copy:** date, kind (scheduled, manual, before a restore), node it was made on, size,
     complete or incomplete, metadata pending. The default is the newest complete copy.
  2. **Mode:** three cards with what each one does and does not touch. "In place" is disabled when
     the stack's node is not connected. "Full stack" is disabled when no other node is connected.
     Each disabled card says why.
  3. **Target:**
     - Mode 1: items, all selected by default, with sizes from the manifest; missing volumes with a
       "create" switch.
     - Mode 2: node, then items with editable new names.
     - Mode 3: node list with badges (Portainer, architecture, agent version), the origin state
       (running and reachable, stopped, unreachable), and the recreate route that will be used,
       with the reason when it is not the expected one.
  4. **Checks:** the preflight list (icon plus text for each level), live while checks run.
     - Per-check actions: tick each non-empty target, tick "overwrite these files" (paths only),
       accept each yellow warning, switch route.
     - A link "Download the definition" (stage 4 download, step-up) on `unsafe_setting` and on route
       fallbacks.
     - "Check again" when results are older than 30 minutes.
  5. **Confirm:** a summary of what will happen, in order, in plain words. For example: "the stack
     on node A will be stopped and its restart policy set to "no"; its volumes will be overwritten
     with the copy of 9 Dec 05:12; the stack will be started again".
     - Mode 1: safety copy switch, on by default. Turning it off shows a second tick, "I understand
       the current data cannot be recovered after the restore".
     - Modes 1 and 3: typed stack name and the step-up dialog.
- **Progress page** (`/restores/:id`):
  - the parent's steps with state and duration;
  - each child with a link to its Activity page (stage 6: log, progress "written" instead of
    "read", result);
  - the origin and arrival states;
  - the downtime so far.
  - In `waiting_portainer`: "Try now" and "Recreate with Ferryway instead".
  - On failure: what happened and what to do, with the matching action ("Restore the safety copy",
    "Retry", "Start the stack as it is", "Retry the stop on the arrival node"). After mode 3: the
    remnant list and the reverse-proxy reminder.
  - Polling every 2 s while running, then stop (stage 6 pattern).
- **Stack page:** "left on node X" block for remnant claims (containers, volumes, restart policy
  "no", what to remove by hand, "Forget"); a banner when point 31 stopped a remnant; node history
  (`stack_node_history`).
- Every string in both catalogs. Every state is shown as text plus icon. No text or screen is taken
  from another product.

## Alerts (stage 7 hooks)

- `stack_not_restarted` (critical, lasting, key `stack:<id>`): mode 1 start not healthy; mode 3
  arrival not healthy without rollback; origin not healthy after a rollback; `rollback_blocked`.
  The parameters are the container name and its last state, as the hook expects.
- `alerts.stack_restarted` closes it when a later start of that stack (a restore start, a backup
  restart, an origin restart) is healthy.
- `stack_not_restarted` also when an administrator closes an origin `stack.stop` of mode 3 whose
  outcome was unknown (reason `stop_outcome_unknown`, no container list: a relocate hold may keep
  the stack down there), and when "start anyway" ends not healthy (reason `not_healthy`); a
  healthy "start anyway" raises `stack_restarted`.
- `operation_unknown`: children, through the stage 6 rule (1 h).
- No other alert is raised by a restore: restores are interactive and their outcome is on the page.
  The new event for point 31 is a request to stage 7 (integration points).
- At the integration (see "Integration (13 Dec)") the hooks became async, "start anyway" not
  healthy got its own reason `start_anyway_not_healthy`, and point 31's event was added to stage 7
  as `stack_running_on_left_node`.

## Timeouts

| What | Value | Where |
| --- | --- | --- |
| Draft plan | 24 h, then `discarded` | central |
| Preflight result validity | 30 min | central |
| Child delivery deadline | send + 5 min | central (stage 6) |
| `stack.stop` stop phase | 10 min | agent |
| Hold idle timeout (in place) | 60 min of no long operation | agent |
| Hold (relocate) | none | agent |
| `stack.start` health | stack `health_timeout_s` (default 300 s), 10 s stability | agent (stage 6 rule) |
| `restore.data` | 24 h (agent default and maximum) | agent |
| `restore.data.check` | 10 min | agent |
| `restore.images.check`, `restore.stack.check` | 30 min | agent |
| `restore.stack.recreate` | 60 min | agent |
| Read grant | delivery deadline + timeout + 10 min | central (stage 5) |
| Portainer wait | retry every 2 min, 24 h | central |
| Queue (parent `waiting` for locks) | 12 h, then `skipped` (`queue_expired`) | central (stage 6 value) |

## Tests

- **Python unit** (SQLite and PostgreSQL):
  - Plan and check evaluation from inventory, manifest and catalog fixtures: every check id at each
    level, stale results, `PATCH` re-runs.
  - Parent state machine with fake children: every row of the failure tables, the rollback gates
    (origin never started while an arrival child is `unknown` or the arrival stop did not succeed),
    point 29.
  - Dispatcher: children run under the parent's locks; the parent takes all locks in one
    transaction (two concurrent parents on the same nodes, one waits); locks released in
    `waiting_portainer`; the stage 6 re-check is replaced for children (a revoked origin does not
    skip arrival children).
  - Grants: read grant per reading child with the long `expires_at`; refused for the
    non-repository types; write grant only for the safety copy.
  - Claims: inventory of a `reserved` or `remnant` key creates no `Stack`; switch transaction
    (key, node, history, waiting operations moved); rollback turns `reserved` into `remnant`; claim
    closed when the key disappears.
  - Backups during a restore: waiting backup `skipped`, manual 409, round skip reason;
    `outcome_unknown` refusal.
  - Central restart: a running parent waits for its child, then takes the failure path and never
    goes forward.
  - Portainer route selection rules and request body (fake Portainer; `Env` values never in logs,
    audit or answers).
  - Step-up spent only on an accepted start; typed name checks.
  - Leak test (specification): definition text, environment values and the repository password
    never appear in logs, audit rows, alert parameters, the restore row or API answers.
- **Go unit** (agent, new operations): hold journal writes before the first stop; SET_NO before
  stop; idle timer paused while a long operation runs; release at idle and at agent start for
  `RESTORE_IN_PLACE`, never for `RELOCATE`; `HELD` start of `stopped_by_agent` only; `LISTED`
  fallback; `HOLD_NOT_FOUND`; `HELD` refusal; backup of a held stack refused; cancel in each phase;
  `StackHoldState` in `Resync`; pruning of relocate holds whose containers are gone.
- **Go integration** (real Engine, `${FW_IT_PREFIX:-fw-it-hold}-*` objects, `./dev
  go-it-restore`): stop with policy "no", daemon-independent check that the policies are "no",
  start puts them back; agent killed while held (in place: stack started at agent start; relocate:
  stays stopped); `restore.data.check` and `restore.stack.check` write nothing (target volume and
  working directory unchanged, no container created).
- **Web** (Vitest): wizard steps and disabled cards with reasons, check list actions (ticks,
  accept, route switch), confirmation text per mode, safety-copy double tick, typed name and
  step-up dialog, progress page actions per failure, remnant block, catalog keys present in en and
  it.
- **E2E** (`./dev e2e`). Topology: central, Caddy, rclone (stage 5) and two nodes, each a
  `docker:28.0.4-dind` container (the harness's pinned node image) running its own agent (two
  separate Engines: `fw-e2e-<id>-node-a`, `fw-e2e-<id>-node-b`), plus two Portainer CE instances at
  the harness's pinned version (2.45.5; the 2.39.x line with `FW_PORTAINER_VERSION`, as in
  stage 4) (`fw-e2e-<id>-portainer-1`, `-2`) that reach
  the nodes' Engines through the Portainer Agent. Portainer is registered only in the Portainer
  scenarios; a node is linked to one environment at a time (stage 4 matching). Fixture
  stack `fw-e2e-app`: a `db` service with a healthcheck and a named volume, an `app` service that
  serves a value read from its volume over HTTP, a bind folder under `/srv/fw-e2e-app`, and an
  external network. Fixture data includes owners 999 and 1234, modes 0700, 0400 and 2755, a
  symlink, a hard link and an old mtime.
  - **P12 (in place, node A, Compose files):**
    1. Back up the stack.
    2. Record a manifest of every file (SHA-256, size, mode, owner, mtime, link target) with a
       checker container mounting the volumes and the bind folder read-only.
    3. Change, add and delete files and change a mode.
    4. Run the in-place restore through the API with the typed name and a TOTP computed in the
       test.
    5. Assert: a `pre_restore` copy exists; the restart policies were "no" during the write (sampled
       by the test) and are back afterwards; the stack is healthy; the recomputed manifest is
       identical to the recorded one, including the root of each volume.
    6. Then "undo" from the safety copy, and assert the manifest equals the modified state.

    Also: skipping the safety copy needs the second tick and is audited; a volume used by a
    container outside the stack is red and nothing stops; a failure injected during the write
    (repository server paused, short `timeout_s`) still restarts the stack and ends `data_failed`.
  - **P13 without Portainer (origin running and reachable):**
    1. Mode 3 from node A to node B with no Portainer instance registered, so the agent Compose route is
       used.
    2. Assert: the stack on node A is stopped with restart policy "no", and a daemon restart of node
       A's dind leaves it stopped; on node B, the volumes, the bind folder and the external network
       are created and the stack is healthy; the HTTP value equals the copied one.
    3. Assert the same `stack.id`, `node_id` = B, the same repository, one `stack_node_history`
       row, and a remnant claim on A.
    4. A following "back up now" writes to the same repository with the previous copy as parent
       (data added ≪ size). The round entry of the stack is unchanged.
  - **P13 without Portainer, single container, origin unreachable:**
    1. Stop node A's agent.
    2. Restore a standalone container to node B through the description route, and assert it is
       healthy and switched.
    3. Start node A's agent with the container running there, and assert it gets stopped with
       policy "no" (point 31 default) and the banner shows.
  - **P13 with Portainer (two instances, no name clash):**
    1. Node A is an environment of instance 1, node B of instance 2.
    2. A stack is created in Portainer 1 on node A, backed up, and restored in mode 3 to node B.
    3. Assert the stack is created through `POST /api/stacks/create/standalone/string` (Portainer 2
       lists it on node B's environment), is healthy, and is linked (`portainer_stack_id`, instance
       2) after the switch. The Portainer stack on node A is still listed by Portainer 1, stopped.
  - **Same instance (closes open point 2):**
    1. Instance 2 is removed and node B's environment is added to instance 1.
    2. A second Portainer stack on node A is restored in mode 3 to node B.
    3. Assert the stack is healthy and switched, either created by Portainer on node B's environment
       or recreated by the agent with reason `portainer_refused`. The test records which, and the
       Portainer stack on node A is untouched.
  - **Rollback:** a stack whose image cannot start on node B (an entrypoint that exits) with the
    origin running. Assert: arrival stopped with policy "no", then origin restarted and healthy;
    `not_healthy_rolled_back`; remnant claim on B; no moment where both run (the test samples both
    Engines every second).
  - **Mode 2:** restore a volume and the bind folder into new volumes on node A while the stack
    keeps running. Assert the stack's containers were never stopped (`StartedAt` unchanged), the
    new volumes hold the copy (manifest equal), and their labels are set.
  - **Portainer down:** pause the Portainer container during a mode 3, assert `waiting_portainer`
    with the data restored and locks released, unpause, assert the stack is created on the next
    try.
  - Acceptance tests closed: P12, P13.

## Integration points

- **Stage 10 agent design:**
  - This design replaces the agent design's mode 3 steps 1 and 7: the origin is always stopped
    with the agent's `stack.stop` (never Portainer's stop, which removes the containers), and a
    failure before the switch rolls back by itself under the gates of point 28 instead of only
    offering a restart.
  - `stack.stop`, `stack.start`, `restore.data.check`, `restore.stack.check`, `BIND_TO_VOLUME` and
    `StackHoldState`, as specified above. Agent design integrator note 0 is answered by them.
  - The agent's restore results move to the stage 6 journal (agent design note 2); holds use that
    same journal.
- **Stage 6:**
  - `operations.parent_id` and `restore_id`; dispatch of children under the parent's locks; the
    replaced re-check for children; the `restore_in_progress` skip and 409 (also returned by
    `BackupService.request`, which stage 8 maps to a skipped round item).
  - Dispatcher and startup rule skip the `restore` parent by its type (point 36).
  - The safety copy uses the unchanged backup with `copy_kind = pre_restore` and `restore_id`.
  - The Activity page shows the type `restore` and links children to their parent.
- **Stage 5:**
  - Read grants for the restore child types with `expires_at` = deadline + timeout + 10 min.
  - The refused-types list gains `restore`, `stack.stop`, `stack.start`, `restore.volume.create`,
    `restore.network.create` and `restore.restart_policy`.
  - Maintenance stays excluded while the parent holds the shared repository lock (stage 5 point 23
    covers the children).
- **Stage 4:**
  - Inventory processing consults `stack_key_claim` before creating or changing a `Stack`.
  - The Portainer client gains `create_standalone_string_stack` and a stack listing by name.
  - Definition reads are requested after a switch; the download endpoint is reused by the wizard.
- **Stage 7:**
  - `stack_not_restarted` and `stack_restarted` are used as defined.
  - Requested: a new event "a stack was found running on the node it left" (high, instant, key
    `stack:<id>`) for point 31.
- **Stage 8 (scheduling):**
  - A round skips a stack with an open restore (`restore_in_progress`) and counts it as not
    succeeded.
  - After a switch, the stack belongs to its new node for the "two nodes per round" limit.
- **Stage 9 (retention):** `pre_restore` copies follow the 14-day rule of `retention/policy.py`.
  Stage 10 provides `restores.open_copies(db, repository_id)`: the copies chosen by restores whose
  parent has started and is not final. Stage 9 keeps them (`in_use`), also while a restore waits
  for Portainer with its locks released. The copy chosen in a draft plan is not protected, and
  `start` reports `copy_gone`. Cleanup and checks wait for the parent's shared repository lock.
- **Stage 11 (catalog):** exports `restore`, `stack_key_claim`, `stack_node_history`; a switch
  triggers a catalog copy. After rebuilding a central, open restores are restored as `failed`
  (`central_restarted`), and holds on the agents resolve as in point 32.
- **Phase 2 (migration):** reuses `stack.stop` (`RELOCATE`), the claims, the switch and
  `stack_node_history`, and adds remnant removal and image import.
- **Phase 3 (restore test):** reuses `restore.volume.create`, `restore.data` and the item model,
  with its own volume prefix.

## Open technical points

1. **Single stop for the safety copy.** A `backup` that runs inside an in-place hold (no stop, no
   start) would cut the downtime to one stop and make the safety copy match the restored state
   exactly. It changes the stage 6 backup and touches the guaranteed-restart decision, so it is
   left for later.
2. **Portainer stack names across environments.** Whether one Portainer instance accepts the same
   stack name on two environments is not tested on 2.39.x and 2.45.x. The restore works either way
   (point 26, "Name refused"). The same-instance e2e scenario records the answer.
3. **Portainer create, stop and delete calls** on the supported versions are still on the
   specification's list of things to test in phase 1. The rollback uses the agent's stop, not
   Portainer's, so it does not depend on them.
4. **Relative bind paths and `env_file`** in a Portainer string stack: the route falls back to the
   agent on purpose. Whether Portainer resolves them the same way on local-socket and agent
   environments is not tested.
5. **Free disk space and network interfaces** on the arrival node are not checked before the
   restore in phase 1 (the check operation belongs to migration). A full disk or a missing macvlan
   parent fails at the data or network step, and the failure path applies.
6. **`restic restore --dry-run`** could give the number of files that `--delete` would remove, for
   the confirmation text. Its JSON output in 0.20.0 is not checked.
7. **Daemon restart during a relocate hold** relies on restart policy "no" (Docker documentation).
   The e2e restarts the dind daemon; a real host reboot is not tested.

## Integration (13 Dec)

The central side was built on the wave B base and replayed onto `main` after stages 7, 8 and 9
and the web UI track. Decisions taken there:

1. **Migration:** `s10_0001` became `0011` (down revision `0010`, file `0011_restores.py`); the
   Alembic line is 0001–0011. `operations.parent_id` and `ix_operations_parent_id` belong to
   revision 0010 (stage 9 window jobs use them too): 0011 adds them only when absent and never
   drops them, so a downgrade to 0010 gives back exactly revision 0010's schema, and 0010's own
   downgrade drops them once `restore_id` is gone. Tested on SQLite and PostgreSQL on a populated
   database, 0009 → 0011 → 0010 → 0011 → 0009, and 0008 → head → 0008
   (`test_restore_migration.py`).
2. **Alerts** (`notify/restore_hooks.py`, `AlertRestoreHooks`, set as `Runtime.restore_alerts`
   by the application). The `RestoreAlerts` hooks are now async and awaited after the restore's
   own commit, in the order the conditions happen (a scheduled task could have let a "restarted"
   overtake the "not restarted" it closes). Each hook writes in a short transaction of its own;
   a failure is logged by error type and never changes the restore.
   - `stack_not_restarted` gained `reason`, `variant` and `node_id` in stage 7: the restore sets
     `variant: "restore"` (title `titleRestore`), a reason code filtered by `safe_code`
     (`not_healthy`, `origin_not_healthy`, `rollback_blocked`, `stop_outcome_unknown`,
     `start_anyway_not_healthy`; texts under `alerts.restoreReasons` in en and it, exported to
     the channel catalog as `reasons.restore`) and the node where the stack should run (in mode 3
     not yet the stack's node). The first container that is not up is split from the restore's
     `"<name>: <status>/<health>"` and filtered as for the backups. The operation link is the
     restore parent.
   - `stack_restarted` closes it; `operation_unknown` does nothing (stage 7's alert worker
     raises and closes it for every operation type that is not a fast read, restore children
     included).
   - `stack_running_on_left_node`: new stage 7 event, high, one-shot, key `stack:<id>`, node =
     the node the stack left, operation = the new `stack.stop`. Not in the specification's event
     table (owner question in the integration report; default: added).
   - `stack_running_on_two_nodes` (22 Dec): critical, lasting, key `stack:<id>:node:<id>`, node =
     the node the stack left, operation = the `stack.stop` that did not succeed (point 31).
     `stack_stopped_on_left_node` closes it.
3. **Stage 9:** `Runtime.copies_in_use = OpenRestoreCopies()` (`restores/service.py`), the set
   of `open_copies`. A started restore's copy is refused by a forget (`copy_in_use`) until its
   parent is final; a draft protects nothing.
4. **One repository lock.** `backup.locks.try_acquire` now takes `SELECT ... FOR UPDATE` on the
   repository rows of the repository locks it is asked for, the row `maintenance.locks.hold`
   and the stage 6 stale-lock removal take before their exclusive row. The restore parent (at
   the start and when it takes its locks again after waiting for Portainer) and the preflight
   checks that read the repository therefore never insert their shared row beside
   maintenance's exclusive one on PostgreSQL. A preflight check that reads the repository is
   the exception (`lock_rows=False`): in the same transaction it creates its read grant under
   the stage 5 guard, which maintenance takes before the row, so holding the row there could
   hang both; the grant made and committed under the guard excludes maintenance instead. The
   children's read grants go through `destinations.grants.granting` (refused while the
   repository is marked), and the safety copy is a stage 6 backup under the parent's locks.
   Restores that find the exclusive row wait for the 2 s sweep.
5. **Web** (point 37): the menu page keeps the route name `restore` (the sidebar entry of the
   web UI track) and the progress page is `restore-run`; the stack page's Backups tab has a
   Restores section (the restore in progress, the last five, what a mode 3 restore left on the
   node the stack came from, "Restore this stack" for administrators); each copy has a
   "Restore" link to the wizard with `?copy=`; the Activity list names the restore types and
   links a restore's operations to the restore page; the operation page links to the restore
   and to the parent operation (`OperationOut.parent_id`, `restore_id`). The track's views use
   the theme tokens instead of the default Tailwind colours, which the web UI track removed.


## End-to-end proofs (13 Dec)

`./dev e2e` now runs P12 and P13 with real containers (`tests/e2e/restore.py`): mode 1 and
mode 2 on the backup test's Compose stack, mode 3 to a new node by the agent's Compose route
(no Portainer there yet) and, after a Portainer CE server is started on that node and
registered, mode 3 of a second Compose stack by the Portainer route. Two product bugs surfaced
and are fixed:

1. **Portainer deploys after answering.** Portainer CE 2.45.5 answers
   `POST /api/stacks/create/standalone/string` within milliseconds with `Status` 3
   (deploying) and runs `compose up` afterwards (observed: no container right after the
   answer, the container a few seconds later; `Status` 1 when active, 4 with a
   `DeploymentStatus` message when the deployment failed). The `stack.start` CHECK sent at once
   found no container (`stack_unknown`) and the restore rolled back. The Portainer route now
   reads the created stack until it leaves `Status` 3 (at most 5 minutes,
   `PORTAINER_DEPLOY_WAIT`; a read error or the limit ends the wait and the agent's check
   decides). `Status` 4 fails the recreate (`recreate_failed`, `portainer_error: deploy`) and
   takes the rollback of "created nothing", arrival stop first. `PortainerStack.status` carries
   the value.
2. **A completed rollback showed as failed.** After a rollback whose origin start was healthy,
   the parent closed with `done="origin_start"`, which is not a step name, so the `rollback`
   step was still running at the close and was marked `failed`. It is now marked `done`.

## Definition-only copies (owner decision of 11 Dec)

A stack with nothing to copy gets a copy that holds its definition only (stage 6 design item
31): `backup_copies.definition_only`, an empty data snapshot written by the central and the
usual metadata snapshot. Such a copy recreates the stack on another node (mode 3) and nothing
else:

- `create_plan` refuses modes 1 and 2 with `definition_only_copy` (422); the wizard marks the
  copy "Definition only" and disables those two modes with the reason.
- The items check is green with `restore.checks.definition_only` instead of the red
  `nothing_selected`; network volumes still come as recreate-only items.
- The `data` step finds no data item, writes nothing and goes on to `recreate` (no
  `restore.data` child); the recreated stack starts with empty volumes.
