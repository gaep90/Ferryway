# Phase 2 design – stack migration (central)

Contract for phase 2, central side. Behaviour source: the specification, sections "Migrazione"
(phases A–D, rollback, single-node guarantee, networks, images), "Modello dei dati" (migration
entity, copy kinds), "Pianificazione" (one long operation per node, locks), "Conservazione"
(migration copies kept until the confirmation), "Centrale" (actions that ask for the 2FA code
again, audit, startup), "Notifiche" (migration waiting 7 days), "Perdita del centrale e recupero"
(catalog copy), "Interfaccia web" (migration wizard) and the phase 2 proofs.

Owner decisions used (never contradicted here):

- Migration only between nodes registered in a Portainer (1 Dec).
- It uses the volume backup; when there is no recent one it makes a new one (1 Dec).
- A hot copy is acceptable, except for databases. A short final stop copies the last differences
  (1 Dec). Databases are copied cold only, also in a migration (1 Dec).
- A stack never runs on two nodes at once (1 Dec).
- External networks are read on the old node and recreated identical on the new one (1 Dec).
- Locally built images are copied from the old node to the new one, with a warning before
  starting (1 Dec).
- Published ports are checked free on the arrival node (1 Dec).
- Reverse proxy: only a reminder in the first version (1 Dec).
- One repository per stack (4 Dec); one long operation per node (9 Dec).
- A stack restored in full on another node stays the same stack (10 Dec): the migration keeps
  that rule (identity, repository, rounds, history).
- A node reaches a repository only while an operation assigned to it runs on that repository,
  read-only for a restore (10 Dec).
- 2FA mandatory; two roles, only administrators launch operations (10 Dec).
- A rebuilt central keeps rounds and clean-up suspended until an administrator confirms that the
  old central is off (11 Dec).
- After a failed restore on another node, "start anyway on the origin" stays blocked while the
  arrival node does not answer (15 Dec). The migration's "back to the old node" follows it.

Inputs, each cited by stage and point:

- Stage 10 central design (`docs/dev/stage10-central-design.md`): the parent and child operation
  model (points 1–4, 36), `stack.stop`/`stack.start` and holds (point 6, section "New agent
  operations"), the `RELOCATE` hold, the rollback gate (point 28), key claims (13), the identity
  switch (14), Portainer route and adoption (26, 44, 63, 66, "Portainer route"), central restart
  (32, 59), the recovery-hold closing of inherited work (point 67, stage 11 Resolved 22).
- Stage 10 agent design (`docs/dev/stage10-design.md`): `restore.volume.create`,
  `restore.network.create`, `restore.data`, `restore.images.check`, `restore.stack.recreate`.
- Stage 6: operation lifecycle, locks, journal, the backup, copy and metadata model.
- Stage 5: data grants. Stage 4: inventory, definitions, Portainer client. Stage 7: alerts.
  Stage 8: rounds. Stage 9: retention and maintenance (`retention/policy.py` already knows
  `hot` and `migration_pending`). Stage 11: catalog copy and recovery hold.
- Destination change design (`docs/dev/destination-change-design.md`): exclusion with restores,
  reused for migrations.

In: the migration record and its lifecycle; phase A checks; phase B pre-copy; phase C switch;
phase D confirmation and removal; automatic rollback; "back to the old node"; cancel; locks and
exclusions; central restart; recovery hold; copies and retention; image copies; the agent
operations the central needs (requested from the agent design); Portainer calls; step-up,
typed name and roles; audit; alerts; API; data model and Alembic revision 0013; catalog copy;
tests; web contract (pages only, for the web design).

Out: the agent side of the new operations (agent design, phase 2); the web pages' layout (web
design, phase 2); automatic reverse-proxy changes (specification: only a reminder); Swarm,
Kubernetes and edge stacks (specification, Portainer section).

Closes the phase 2 proofs (numbered here M1–M8 in the specification's order):

- **M1** a stack with a database migrates without hot copies and the data on arrival are
  identical;
- **M2** a stack with a fixed address on macvlan migrates without two containers ever answering
  the same address;
- **M3** a port taken on the arrival node blocks the migration at the checks, with the stack
  still running;
- **M4** an error provoked during the switch brings the stack back up on the old node by itself;
- **M5** rebooting the old node after the switch leaves the old stack off;
- **M6** a locally built image reaches the new node and the stack starts;
- **M7** after the migration the rounds continue on the same repository and the history stays;
- **M8** before the final confirmation nothing is deleted from the old node.

## Verified

Every external behaviour the design relies on, with its source.

1. **Portainer: the same stack name on two environments of one instance is accepted**, on both
   supported lines. Real test, `spikes/phase2/p2-portainer-names.sh` (one Portainer CE server,
   two `docker:28.0.4-dind` engines added as two environments; invented names): with stack
   `fwp2name` created and running on environment A, `POST /api/stacks/create/standalone/string`
   with the same name on environment B answered 200 and deployed, on 2.45.5 and on 2.39.9. This
   closes stage 10 open point 2 for these versions: the usual topology (one Portainer for every
   node) can use the Portainer route while the old stack is kept intact.
2. **Portainer `DELETE /api/stacks/{id}?endpointId=` removes the containers and keeps the named
   volumes**, also when the containers were stopped beforehand with the Docker API (as the agent
   stops them): 204, no container of the project left, volume `fwp2name_appdata` still present,
   the other environment's stack untouched (same spike, both versions). So the automatic rollback
   ("remove the stack created on the arrival node, volumes stay", specification) can use it, and
   phase D must remove the old volumes itself.
3. **A Portainer stack stopped at Docker level still shows `Status` 1 (active)** in Portainer
   (same spike). The page never uses Portainer's status to say where the stack runs: the agents'
   inventories decide.
4. **Portainer's own stop removes the containers** (stage 0, C5). The old stack is therefore
   stopped with the agent's `stack.stop`, never with Portainer's stop, so it stays intact for
   "back to the old node" (specification, phase D).
5. **Restart policy.** Docker documentation, "Start containers automatically"
   (https://docs.docker.com/engine/containers/start-containers-automatically/): `no` "Don't
   automatically restart the container"; `always`: "If it's manually stopped, it's restarted only
   when Docker daemon restarts or the container itself is manually restarted"; `unless-stopped`
   is not restarted after a daemon restart once stopped. So a stopped `always` container comes
   back after a node reboot unless its policy is `no`: the old stack gets policy `no` (M5).
6. **restic rewrites only what differs.** restic documentation, "Restoring from backup"
   (https://restic.readthedocs.io/en/stable/050_restore.html): with `--overwrite always` (the
   default) "`restore` will verify the existing file content and only restore mismatching parts
   to minimize downloads"; `--delete` "will then delete all files from the target directory that
   do not exist in the snapshot". The agent's `restore.data` already runs
   `restore <snapshot>:<source> --target <target> --delete` (agent `internal/restore/helper.go`)
   and stage 0 C3 showed identical results. So phase C's restore on volumes filled in phase B
   writes only the differences and leaves them identical to the final copy (M1).
7. **Image transport.** Docker CLI reference, `docker image save`
   (https://docs.docker.com/reference/cli/docker/image/save/): a tar archive that "Contains all
   parent layers, and all tags + versions"; `--platform` saves one platform variant. The agent
   design chooses the Engine API calls behind it.
8. **macvlan parent.** Docker documentation, "Macvlan network driver"
   (https://docs.docker.com/engine/network/drivers/macvlan/): `parent` is "the interface the
   traffic will physically go through on the Docker host"; for a `<if>.<vlan>` parent "Docker
   interprets that as a sub-interface of `eth0` and creates the sub-interface automatically". The
   page does not say what happens with a missing parent, so the check is done before (phase A).
   Recreating a macvlan network from its inspected settings keeps fixed addresses working
   (stage 0, C7, single host).
9. **Compose adopts volumes created with its labels** (stage 0, C6), so phase B's volumes are
   taken over by the stack created in phase C.

## Resolved

Technical points settled here. Where a point touches an owner choice it says "default adopted"
and is repeated under "Owner questions".

1. **A migration record with several short operations, not one parent.** Stage 10 point 15 says
   a run never waits for a person; a migration waits for one twice (the switch, when the user
   chose "when I click", and the confirmation of phase D, open-ended). So:
   - the row `stack_migrations` holds the whole lifecycle (`state`, below);
   - each active stretch is one parent operation of type `migration` (precopy, switch, return,
     removal), with children exactly as the stage 10 restore parent (point 1), holding its locks
     only while it runs;
   - between stretches no lock is held, and the stack works normally on the node it is on
     (backups and rounds included, M7).
   Stage 8 skips a stack with an active `migration` operation as `stack_busy` (existing rule:
   `LONG_STACK_TYPES`), so rounds skip it only while a stretch runs, never while the migration
   waits for the switch or the confirmation.
2. **The parent type `migration` is central-side,** excluded from the per-node dispatcher and
   from the stage 6 startup rule by its type, exactly as the `restore` parent (stage 10 point
   36). Its `node_id` is the arrival node (Activity filters), `migration_id` links it.
3. **One open migration per stack,** by a partial unique index on `stack_migrations(stack_id)`
   over the non-final states. A migration excludes, both ways:
   - an open restore of the stack (`restore_in_progress` / `migration_open`): restores are
     refused while the migration is not final, also in `switched` (default adopted: a restore on
     the new node would make "back to the old node" meaningless; the user confirms or goes back
     first);
   - an open destination change of the stack (the migration keeps "the same repository",
     specification C6): `PUT /stacks/{id}/destination` and the move answer 409 `migration_open`,
     and a migration plan is red while a change is open;
   - a backup with unknown outcome (stage 6 rule: no new work on a stack while an outcome is
     unknown).
4. **Checks run as in stage 10** (preflight children with `migration_id` and no parent, their own
   node lock, results valid 30 minutes, `PATCH` reruns the affected checks, generation counter).
   Each check has an id, a level (`red` blocks, `yellow` needs an explicit acceptance, `green`
   informs), a message key and safe parameters. The stack keeps running (specification A).
5. **Ledger of what the migration made on the arrival node.** Phase B creates and fills volumes
   and bind folders, creates networks and loads images. Checks "Nomi" and "Cartelle in bind" are
   red for non-empty objects with the stack's names; without a record, a migration would block
   its own switch and every retry. The row keeps `arrival_objects` (JSON: kind `volume` | `bind`
   | `network` | `image` | `portainer_stack`, name, `created` (did not exist before), `filled`
   (written by this migration), `at`). Volumes created by a migration also carry the label
   `io.ferryway.migration=<migration id>` next to the Compose labels. Consequences:
   - a target in the ledger is green in the checks ("filled by this migration, will be
     updated");
   - phase C's `restore.data` sends `RestoreDataItem.overwrite_nonempty = true` (stage 10 point
     58) for ledger targets only; every other non-empty target is refused by the agent;
   - a new migration of the same stack to the same node inherits the ledger of the latest final
     migration whose leftovers were not removed (`retry_of`); those targets are yellow ("left by
     the attempt of <date>, will be updated"), since something else may have written there
     since.
6. **Two copies the stage 6 backup cannot make, as new operation types.** The hot copy must not
   stop the stack; the final cold copy runs on a stack already stopped and held by `stack.stop
   RELOCATE`, which the agent refuses to back up (`stack_held`, stage 10 agent rule 1), and a
   stage 6 backup would start the stack again. Flags on `backup` would be ignored by an older
   agent (proto3 drops unknown fields) and that agent would stop or restart the stack (stage 10
   point 11). So: `backup.hot` and `backup.held` (section "Requested agent operations"). An agent
   that answers `UNKNOWN_TYPE` makes check `agent` red: nothing is sent.
7. **Pre-copy source.** At the start of phase B the central picks the source copy:
   - the newest live copy with data of the stack in its current repository (`ok` or
     `meta_pending`, not definition-only, not an image copy), any kind;
   - stack without a database: if that copy is older than 24 h, or absent, a hot copy
     (`backup.hot`) is made and used;
   - stack with a database (`Stack.has_database`, "in doubt treated as a database",
     specification): never a hot copy; the newest non-hot copy is used whatever its age; when
     there is none, phase B runs one ordinary stage 6 backup (`copy_kind = migration`, the
     stack's usual stop, downtime limit and guaranteed restart), after a yellow acceptance that
     says the stack will be stopped for a copy during the pre-copy (default adopted).
   - The age limit is 24 h (specification), measured at the start of phase B.
8. **The final cold copy is incremental on the pre-copy.** `backup.held` gets the pre-copy's data
   snapshot as `parent_snapshot_id` when the source was made on the origin node (hot or cold),
   otherwise the stage 6 parent. Stage 6 B3 showed that `--parent` avoids re-reading unchanged
   files; only differences are uploaded (specification C2).
9. **Definition used for the new stack.** The switch requests a definition read on the old node
   before the stop (C0). The final copy points to that definition version (stage 6 metadata), and
   phase C creates the stack from it. If its signature differs from the definition version the
   pre-copy's image checks used, the switch stops at C0 with `definition_changed` (nothing
   changed) and the page offers "Run the pre-copy again". So images pulled or imported in phase
   B always match the definition created in phase C.
10. **The final copy must be `ok` before the restore.** C3 writes data only (a `meta_pending`
    copy is enough), but the agent recreate route reads the definition from the metadata
    snapshot. The parent waits after C2 until the copy is `ok` (stage 6 metadata write), at most
    10 minutes, then takes the failure path of C2. On the Portainer route the central creates the
    stack from the decrypted definition version and does not wait.
11. **Recreate route.** Phase C creates the stack through Portainer (specification C4) when the
    stage 10 Portainer-route rules hold (section "Portainer route" there: a Portainer part
    without additional files, or exactly one Compose file without `env_file`, `extends`,
    `include`, relative bind sources or `build`). Otherwise the agent recreates it
    (`agent_compose` or `agent_description`, stage 10 point 12), a yellow check with the reason
    that must be accepted (default adopted; the alternative, refusing such stacks, is an owner
    question). A single container always takes the description route (stage 10).
12. **Portainer name.** Verified point 1: the name of the old Portainer stack can be used on the
    arrival environment while the old stack exists. The check lists the instance's stacks: a
    stack with that name on the arrival environment is red (`portainer_name_taken`); on another
    environment it is green. Adoption after a lost answer follows stage 10 points 63 and 66. When
    the two nodes belong to two instances, the arrival instance is used.
13. **Single-node guarantee** (specification), enforced by four rules:
    - order: the old stack is stopped (C1, hold `RELOCATE`, restart policy `no`) before anything
      is created on the arrival node (C4);
    - restart policy `no` on the stopped containers (Verified 5), and a `RELOCATE` hold never
      restarts by itself (stage 10 point 6);
    - the central refuses any start of the stack on a node that is not its current node
      (stage 10 mode 3 step 3), and a remnant found running is stopped again (stage 10 point 31,
      alert `stack_running_on_left_node`);
    - every start on the other side (rollback, "back to the old node", "start anyway") waits
      for the stage 10 gate: an arrival `stack.stop{RELOCATE}` that succeeded (or answered
      `STACK_UNKNOWN`) and no arrival child in `sent`, `running` or `unknown`.
14. **macvlan and ipvlan networks** (proof M2). The check compares the parent interface with the
    arrival node's interfaces (`migration.check`). Missing parent: red, with the list of the
    arrival node's interfaces; the user picks one (`interface_map`, specification "Ferryway asks
    which one to use"), and the check turns green with a note. A parent `<base>.<vlan>` whose
    base exists is green: Docker creates the sub-interface (Verified 8). The network is created
    with the same name, driver, options, IPAM pools and labels; only `parent` follows the map.
    Fixed container addresses stay in the definition (specification "Reti"). Two containers never
    answer the same address because of point 13. A stack whose every container has its own
    address on a macvlan/ipvlan network and publishes no port gets no reverse-proxy reminder
    (specification).
15. **Images** (proof M6). An image counts as locally built when the arrival node cannot pull it
    (specification "Immagini"). The check asks the arrival node (`migration.check`, registry
    query, no pull) for every image reference of the definition:
    - pullable or present: green; phase B pulls it (`restore.images.check{pull=true}`), so C does
      not wait for downloads;
    - not pullable but present on the old node (by image id from the old node's inventory):
      yellow "will be copied", which the user must accept (decision: a warning before starting);
    - neither: red.
    Phase B exports the images to copy on the old node into the stack's repository (one copy of
    kind `image`) and imports them on the arrival node. A different architecture of the two nodes
    is red (specification table), so an exported image always fits the arrival node.
16. **Bind folders.** Bind sources of the stack (not on the system list, stage 4) are copied to
    the same absolute path. A path that exists and is not empty on the arrival node is red
    (specification), unless it is in the ledger (point 5). System-path binds (the Docker socket,
    for example) are not copied; the check lists them and says they must exist on the arrival
    node (yellow when `migration.check` does not find them). Network volumes (NFS, CIFS, plugin)
    are recreated with their saved options and no data (stage 10 point 18).
17. **Items.** Default: every volume and bind folder of the stack is migrated, also those
    excluded from backups (a migration moves the stack "complete", specification). The wizard
    lets the user untick items; an unticked item is created empty on the arrival node (volume)
    or left absent (bind folder), and is listed in the confirmation. Default adopted, owner
    question.
18. **Disk space.** `migration.check` reports the free bytes of the filesystem holding the
    arrival Docker root directory and of each bind target (its nearest existing ancestor).
    Needed bytes per filesystem: the item sizes (manifest `regular_file_bytes` of the newest copy;
    for an item not in any copy, the size `migration.check` measures on the old node) plus the
    images to copy (inventory `size_bytes`), plus a margin of 10 % with a minimum of 1 GiB
    (default adopted). Not covered: red.
19. **Ports** (proof M3). A published port of the stack's definition conflicts with:
    - a port published by a container on the arrival node (inventory `PublishedPort`), or
    - a port in use on the arrival host as `migration.check` probes it (processes outside
      Docker);
    with the same protocol and port when either host IP is unspecified (`0.0.0.0`, `::`, empty)
    or both are equal. A conflict is red. The stack is never touched by the checks.
20. **Switch timing.** The start request carries `switch_mode`: `manual` (default adopted: the
    migration waits in `precopied` and the switch, which stops the stack, needs its own click
    with typed name and step-up) or `auto` (C follows B at once, under the same locks). There is
    no expiry in `precopied`; the switch reruns the checks that can change (C0).
21. **Downtime limit during the switch.** The stack's downtime limit (owner decision of 10 Dec,
    for backups) applies to the final copy C2: past it the copy is cancelled and the rollback
    runs, the stack restarts on the old node (default adopted). The other steps have their own
    timeouts (section "Timeouts"). The page shows the downtime so far and the estimate (the size
    of the differences is unknown before C2; the estimate is the duration of the last pre-copy
    step at most).
22. **Automatic rollback before C6** (specification "ritorno indietro"):
    - a failure at any step from C1 to C5 takes the stage 10 mode 3 failure path, with its
      gates (point 13);
    - the stack created on the arrival node is removed after the arrival stop: Portainer
      `DELETE` (Verified 2: containers removed, volumes kept), or the agent's `stack.remove`
      without volumes on the agent route;
    - the old stack's policies are put back and it is started (`stack.start{HELD}`) only when it
      was running at C1;
    - volumes and bind folders filled on the arrival node stay (ledger), for a faster retry;
    - the alert `migration_rolled_back` (high, one-shot, new) goes out;
    - the migration returns to `precopied` with `last_failure`, offering "Switch again" and
      "Cancel the migration". When the gate cannot be satisfied, it goes to `blocked` (stack
      down on both nodes, critical `stack_not_restarted`, actions as stage 10
      `rollback_blocked`).
    The stage 10 exception (switch anyway when the origin was not running, point 29) does not
    apply: a migration always rolls back before C6. When the stack was stopped before the
    migration, the rollback leaves it stopped on the old node.
23. **The switch transaction (C6)** is the stage 10 point 14 transaction with reason `migration`:
    node, key and Portainer link of the `Stack` row change; a `stack_node_history` row; the
    reserved arrival claim becomes the stack's key; the old key becomes a `remnant` claim with
    `migration_id`; waiting operations of the stack move; audit `stack.node_change`. The same
    transaction sets the migration to `switched` (`switched_at`) and stores the old node's
    Portainer stack id (`origin_portainer_stack_id`) for a return or for phase D. Repository,
    destination, rounds, copies, definition versions and history stay on the same row (M7).
24. **Phase D only after the user's confirmation, gated.** `POST .../confirm` (typed name,
    step-up) is accepted when:
    - the migration is `switched`;
    - a fresh inventory (at most 3 minutes, requested by the call) of the arrival node shows the
      stack's key with its containers present;
    - no child of the migration is `unknown`.
    The call writes `confirmed_at` before anything is deleted: from then on "back to the old
    node" is refused and a central restart resumes the removal. When the old node is not
    connected, the removal waits for it (state `removing`, page "waiting for <node>"); "Close
    without removing" (typed name, step-up) leaves the remnant claim open, as stage 10's
    remnants (for a node that is gone for good).
25. **What phase D removes on the old node** (specification: "stack, containers and volumes"):
    the old Portainer stack (Portainer `DELETE`, Verified 2), then the agent's `stack.remove`:
    the stack's containers, the volumes the stack used there (named, also anonymous) when no
    container outside the stack uses them, and the project networks Compose created for it.
    Kept (default adopted, owner question): bind folders, external networks (other stacks may use
    them), images, the Compose working directory. The page lists what was kept.
26. **"Back to the old node"** (specification), allowed from `switched` until `confirmed_at`, typed
    name and step-up, with the warning that data written on the new node since the switch will
    not be on the old one. Steps:
    1. locks: both nodes, repository shared; recheck (the old node and the new node connected:
       refused with `arrival_unreachable` otherwise, decision of 15 Dec);
    2. optional copy of the new node's data first (a stage 6 backup on the new node,
       `copy_kind = migration`, default on): the data written after the switch stay recoverable
       from the repository (default adopted);
    3. new node `stack.stop{RELOCATE, policy no}` (gate);
    4. old node `stack.start{HELD, hold = C1's stop, restore policies}`;
    5. identity switch back (reason `migration_return`, Portainer link back to
       `origin_portainer_stack_id`), the new node's key becomes a `remnant` claim;
    6. removal of the stack created on the new node, volumes kept (as point 22);
    7. state `returned` (final). The ledger lists what remains on the new node, with "Remove what
       the migration left" (typed name, step-up), which runs a removal operation there.
27. **Cancel.** `POST .../cancel` (admin, no step-up: it is the safe direction):
    - `draft`/`checking`/`ready`: checks cancelled, `discarded`;
    - during phase B: cancel the running child, then `cancelled`; nothing on the old node changed;
      objects on the arrival node stay in the ledger with "Remove what the migration left";
    - `precopied`: `cancelled`, as above;
    - during phase C before C4's create is sent: cancel the child, then the rollback of point 22;
      after a create was sent to Portainer: not cancellable until it is resolved (stage 10);
      after C6: not cancellable (use "back to the old node");
    - `switched`: not cancellable ("back" or "confirm");
    - `removing`: not cancellable.
28. **Hot copies are never visible as copies of the stack:** not in copy pickers (restore wizard),
    not in the overview's "last copy", not a parent of regular backups (stage 6 parent choice skips
    `hot`). They are used only as the pre-copy source and as C2's parent.
29. **Retention** (specification "Conservazione"; `retention/policy.py` already implements the
    rules; `maintenance/plan.py` passes `hot=False, migration_pending=False` today):
    - `record_of` sets `hot` from `backup_copies.hot` and `migration_pending` = the copy's
      migration is not final (any state before `closed`, `cancelled`, `returned`, `failed`,
      `discarded`);
    - hot copies never count and are kept only while pending; migration copies (the final cold
      copy, a cold copy of point 7, the copy before a return) are kept until the migration is
      final, then follow the ordinary rules (they are not regular copies, so they go unless a
      fallback rule keeps them);
    - when a migration becomes final, the central asks stage 9 for the forget step of that stack
      (`MaintenanceService.after_round([stack_id])`), so hot copies disappear at once
      (specification);
    - a copy chosen as pre-copy source is in `copies_in_use` while a migration stretch runs;
    - image copies: see point 30.
30. **Image copies** (`copy_kind = image`). One data snapshot per export (tags `fw-stack`,
    `fw-op`, `fw-kind=image`), no metadata snapshot: the row is `ok` at once and lists the images
    (`image_refs`: id, tags, size; no other content). Kept: the newest image copy holding each
    image id that the stack's current definition still uses (specification: the image "stays
    available for a restore on another node"); older ones are forgotten by stage 9 (default
    adopted, owner question). Stage 9's orphan scan knows them by (repository, snapshot id).
31. **Seven-day reminder.** A sweep raises `migration_waiting` (stage 7, existing event, low,
    lasting, key `migration:<id>`) when a migration is `switched` for 7 days without
    confirmation; `migration_settled` closes it at confirmation or return. It is not repeated
    while open (stage 7: one alert while the condition lasts; default adopted).
32. **Reverse-proxy reminder (C7).** Shown on the migration page and in the switch's audit
    detail: old and new node names, their Portainer environments' public address when Portainer
    reports one (`PublicURL`; to verify in the build), and the published ports. Not shown for a
    stack in the macvlan case of point 14.
33. **Central restart** (task: resume or safe rollback):
    - checks: children end `failed` (`central_restarted`), unsent; "Check again";
    - phase B: resumed. The parent waits for its current child to be final (Resync or admin
      close), then continues from the first step not done. Every B step is repeatable (volume
      create answers `existed`, `restore.data` writes only differences, imports are
      idempotent), and the stack is running on the old node throughout;
    - phase C before C1 was accepted: the switch ends `failed` (`central_restarted`), nothing
      changed, state `precopied`;
    - phase C from C1 to C5: never forward (stage 10 point 32): after the child is final, the
      rollback of point 22 under its gates;
    - C6 is one transaction: committed (switched) or not;
    - after C6 (close steps): finished;
    - return and removal: resumed (both move toward a safe state; the gates hold);
    - the 7-day sweep and waits for Portainer restart from the stored times.
34. **Recovery hold** (stage 11 Resolved 22):
    - no new migration starts (`recovery_hold`, default adopted), no switch, no confirmation, no
      removal: they act on nodes the old central may still drive;
    - an inherited migration with an open stretch ends that stretch `failed` (`recovery_hold`)
      with no step on the nodes; the row goes to `blocked` when the old stack may be held
      stopped (C1 accepted before C6), otherwise keeps its state (`precopied` or `switched`);
    - after the confirmation of the hold, the page offers the usual actions ("back", "confirm",
      "start anyway", "Switch again");
    - "back to the old node" and "start anyway" are allowed while held, with the stage 10 gates:
      they are explicit administrator actions that only restore a running stack.
35. **Step-up and typed name** (specification: migration asks for the 2FA code again):
    start, manual switch, "back to the old node", confirm, "start anyway", "Close without
    removing", "Remove what the migration left" and the admin close of an unknown child each ask
    for the typed stack name (body field `name`) and spend a step-up code in the transaction that
    accepts them; a refused request spends nothing (stage 6 point 25). "Switch again" after a
    rolled back switch is a switch and asks for both. Cancel, checks, `PATCH`, "Run the pre-copy
    again" and retries need the admin role only. Observers read every page and never act.
36. **Definitions stay secret** (stage 10 point 34): decrypted only in memory to plan and for the
    Portainer body; never in a log, audit row, alert, check parameter, ledger or API answer.

## Lifecycle

| `state` | Meaning | Operation running | Locks |
| --- | --- | --- | --- |
| `draft` | plan made, checks not run yet | – | – |
| `checking` | phase A checks running | check children | per child |
| `ready` | checks done, valid 30 minutes | – | – |
| `precopy` | phase B | `migration` parent (precopy) | both nodes, repository shared |
| `precopied` | B done; waits for the switch (manual) or a retry after a rolled back switch | – | – |
| `switching` | phase C | `migration` parent (switch) | both nodes, repository shared |
| `blocked` | a rollback gate cannot be satisfied; the stack may be down on both nodes | – | – |
| `switched` | C6 done; old stack stopped and intact; waits for confirm or return | – | – |
| `returning` | "back to the old node" | `migration` parent (return) | both nodes, repository shared |
| `removing` | phase D, after `confirmed_at` | `migration` parent (removal) | old node |
| `closed` | final: removal done (or closed without removing) | – | – |
| `returned` | final: back on the old node | – | – |
| `cancelled` | final: cancelled before C6 | – | – |
| `failed` | final, set by the system before C6: a node of the migration revoked or deleted, or the stack deleted | – | – |
| `discarded` | final: draft cancelled or expired (24 h without a start) | – | – |

Transitions: `draft → checking → ready → precopy → precopied → switching → switched → removing →
closed`; `switching → precopied` (rolled back), `switching → blocked → precopied | switched` (an
admin action resolved it); `switched → returning → returned`. A failed B step leaves the state `precopy` with
`last_failure` set and no operation open; the page offers "Run the pre-copy again" or "Cancel".

The parent operation of a stretch has the stage 6 states and its own steps (`operation_steps`):

| Stretch | Steps |
| --- | --- |
| precopy | `recheck`, `prepare` (networks, volumes), `source` (hot or cold copy, when needed), `data`, `images`, `close` |
| switch | `recheck`, `definition`, `stop`, `final_copy`, `data`, `recreate`, `health`, `switch`, `rollback` (failure path only), `close` |
| return | `recheck`, `copy` (optional), `stop_new`, `start_old`, `switch_back`, `remove_new`, `close` |
| removal | `recheck`, `portainer`, `remove`, `close` |

## Phase A – checks

`POST /migrations` creates the plan; checks start. Arrival and origin agent checks run in parallel,
agent checks on one node in sequence, as in stage 10.

| Check id | Source | Red when | Yellow when |
| --- | --- | --- | --- |
| `role` | session | not an administrator | – |
| `recovery_hold` | settings | the central is held (point 34) | – |
| `nodes` | nodes, Portainer | either node not connected, revoked, without a Portainer link (`portainer_match != matched`) or its instance did not answer the last test; same node twice | – |
| `agent` | nodes | either agent lacks a needed type (`UNKNOWN_TYPE` seen or protocol too old) | – |
| `stack_busy` | operations, moves, restores | another migration or a restore of the stack is open; a backup is `unknown`; a destination change is open | a backup of the stack is waiting (skipped when a stretch starts) |
| `stack_running` | inventory | – | the stack is not running: it will be created on the new node and started there (default adopted) |
| `repository` | catalog | `missing`, `password_mismatch`, `unreachable`, or the stack has no repository and no copy can be made | `check_failed` |
| `copy_source` | catalog, stack | – | database stack with an old cold copy (age shown); database stack without a copy: a cold copy with the usual stop will run during the pre-copy; items not in the source copy (fully copied during the switch) |
| `items` | inventory | nothing to migrate and no definition | items unticked (created empty or absent); items excluded from backups (copied anyway) |
| `ports` | arrival inventory, `migration.check` | a published port taken (point 19) | the probe is not available for a port range |
| `networks` | inventories | an external network with the same name and other settings (driver, options, subnets, gateway, range, internal, IPv6, parent after the map) | same settings, other labels |
| `macvlan` | `migration.check` | a parent interface missing on the arrival node and no mapping chosen | – (a mapping chosen is green with a note) |
| `images` | `migration.check`, old inventory | an image neither pullable on the arrival node nor present on the old node | an image will be copied (must be accepted) |
| `architecture` | nodes | different | – |
| `disk` | `migration.check` | free space below need plus margin (point 18) | – |
| `names` | arrival inventory, claims, Portainer | a stack, a container with one of the stack's container names, or a non-empty volume with one of its volume names exists on the arrival node, unless in the ledger (point 5); an open claim of another stack on the key; a Portainer stack of that name on the arrival environment | an empty volume with the name exists (adopted); ledger objects of an earlier attempt |
| `binds` | `migration.check` | a bind target exists and is not empty, unless in the ledger | a system-path bind source missing on the arrival node; ledger objects of an earlier attempt |
| `recreate` | definition, `restore.stack.check` on the agent route | `unsafe_setting`, `stack_exists` (stage 10) | agent route instead of Portainer (reason); definition drift flags of stage 4 (the definition is newer than the containers or moved) |

Agent checks used: `inventory` (both nodes), `migration.check` (arrival; origin for sizes of items
not in a copy), `restore.stack.check` (arrival, agent route only, with the newest copy's metadata
snapshot). Their results are stored in `preflight` with safe parameters only (names, paths,
ports, counts, sizes, interface names).

## Phase B – pre-copy

The stack keeps running on the old node. After `start` (typed name, step-up; refused while any
red check or an unaccepted yellow one remains, or results are stale):

1. **Locks and recheck.** Both nodes exclusive, repository shared, in one transaction (stage 10
   point 2). A waiting backup of the stack ends `skipped` (`migration_in_progress`). A `reserved`
   claim is written for the expected key on the arrival node (stage 10 point 13; catalog copy
   requested).
2. **Prepare** (arrival): `restore.network.create` for each external network missing there
   (identical settings, mapped parent); `restore.volume.create` for each volume (name, driver,
   options, Compose labels, `io.ferryway.migration`). `existed` for a ledger volume is fine; for
   any other volume it fails the step (`arrival_changed`). Each result enters the ledger.
3. **Source** (old node, when point 7 asks for one): `backup.hot` (copy `migration`, hot) or a
   stage 6 `backup` (copy `migration`). Write grant on the old node, as stage 6. A hot copy with
   unreadable files is kept (`complete = false`): the final copy carries the rest.
4. **Data** (arrival): `restore.data{snapshot = source copy, items, stack_key = ""}`; read
   grant; new targets need no overwrite flag; ledger targets of an earlier attempt get
   `overwrite_nonempty`. Targets written enter the ledger (`filled`).
5. **Images:** for images to copy, `image.export` on the old node (write grant; one `image`
   copy), then `image.import` on the arrival node (read grant); then
   `restore.images.check{pull = true}` on the arrival node with the source copy's metadata
   snapshot (every image present before the switch).
6. **Close:** `precopied`, the pre-copy's duration recorded; with `switch_mode = auto`, phase C
   starts at once under the same locks.

A failure in B leaves the old stack untouched and running; the stretch ends `failed` with its
reason; the page offers "Run the pre-copy again" and "Cancel the migration".

## Phase C – switch

1. **C0 recheck and definition** (stack still running): locks (both nodes, repository shared);
   fresh inventories (≤ 3 minutes) and the checks that can change (`nodes`, `stack_busy`,
   `ports`, `names`, `binds`, `networks`, `disk` by inventory only); `read_definition` on the old
   node (point 9). Red: `recheck`, back to `precopied`, nothing changed. A change that needs a
   new answer: `preflight_stale`.
2. **C1 stop** (old node): `stack.stop{RELOCATE, set_restart_policy_no = true}`; previous
   policies stored; `origin_action` = `stopped` | `already_stopped`; `first_stop_at`.
3. **C2 final cold copy** (old node): `backup.held{hold = C1's id, parent = pre-copy snapshot}`,
   copy `migration`, not hot; the stack's downtime limit applies (point 21); then wait for
   `ok` (point 10).
4. **C3 restore** (arrival): `restore.data{snapshot = final copy, items, stack_key = ""}`,
   `overwrite_nonempty` per ledger item; restic rewrites only what differs (Verified 6).
5. **C4 create** (arrival): Portainer route — list the arrival environment's stacks, then
   `create_standalone_string_stack` with the final copy's definition (name = old Portainer stack
   name or Compose project name; body as stage 10 point 26), wait while `Status` = 3 (at most 5
   minutes, stage 10 integration); agent route — `restore.stack.recreate`. The created Portainer
   stack enters the ledger.
6. **C5 health** (arrival): Portainer route `stack.start{CHECK}`; agent route inside the recreate;
   the stack's health timeout.
7. **C6 switch** (point 23), then catalog copy requested.
8. **C7 close:** inventories of both nodes, a definition read on the arrival node, the reminder of
   point 32, locks released, downtime = healthy time − `first_stop_at`.

| Failure | Behaviour | Migration after |
| --- | --- | --- |
| C0 red or stale | nothing changed | `precopied` (`recheck` / `preflight_stale` / `definition_changed`) |
| C1 failed (`STOP`, `POLICY`, `JOURNAL`) | the agent already restarted what it stopped | `precopied` (`origin_stop_failed`) |
| C2 failed, timed out or over the downtime limit | old node `stack.start{HELD}` (no arrival object was created as a stack, gate holds without an arrival stop) | `precopied` (`final_copy_failed`), alert `migration_rolled_back` |
| C2's copy not `ok` within 10 minutes (agent route) | as C2 failed | `precopied` (`final_copy_meta`) |
| C3 failed | as C2 failed; arrival targets stay in the ledger | `precopied` (`data_failed`) |
| C4 created nothing (refusal, Portainer `Status` 4, `stack_exists`, `unsafe_setting`) | arrival `stack.stop{RELOCATE}` for the expected key (gate), then old node start | `precopied` (`recreate_failed`) |
| C4 Portainer unreachable | wait as stage 10 `waiting_portainer` (locks released, old stack held, retry every 2 minutes) at most 30 minutes (default adopted: shorter than a restore's 24 h because the stack is down), then the C4 failure path | `precopied` (`portainer_unavailable`) |
| C5 not healthy | arrival stop (gate), old node start, arrival stack removed (point 22) | `precopied` (`not_healthy_rolled_back`) |
| Arrival stop failed or `unknown` | old node not started; critical `stack_not_restarted` (variant `migration`, reason `rollback_blocked`) | `blocked`; actions "Retry the stop on the arrival node", "Start on the old node anyway" (stage 10 point 57 rules) |
| Old node restart after rollback not healthy | critical `stack_not_restarted` (reason `origin_not_healthy`) | `precopied`, failure kept |
| A child `unknown` | parent waits; the hold keeps the old stack down | the path above once resolved (Resync or admin close) |

## Phase D – confirmation and removal

1. **Confirm** (point 24): `confirmed_at`, state `removing`, alert `migration_waiting` closed.
2. **Removal stretch** (old node lock exclusive; waits for the node to connect):
   - recheck: fresh old-node inventory; if a remnant container runs, the stage 10 point 31 stop
     comes first;
   - `portainer`: `DELETE /api/stacks/{origin_portainer_stack_id}?endpointId=` when the old stack
     was a Portainer stack (Verified 2). Portainer unreachable: retry every 2 minutes for 24 h,
     then the stretch ends `failed` (`portainer_unavailable`) with "Retry the removal". A 404
     counts as done;
   - `remove`: `stack.remove{key, hold = C1's stop, volumes, networks}` (point 25). Volumes the
     agent finds used outside the stack are kept and listed (`in_use_outside`);
   - `close`: remnant claim closed (`removed`), the agent's relocate hold pruned with it, ledger
     and kept objects listed, state `closed`, forget step requested (point 29), catalog copy
     requested.

Nothing on the old node is deleted before `confirmed_at` (M8): `stack.remove` and Portainer
`DELETE` on the old node are sent only by the removal stretch, which exists only after the
confirmation.

## Requested agent operations

The central needs these from the phase 2 agent design. Names and field numbers are a proposal
in a new range 400–499 (phase 2), to reconcile at integration with that design. Each new type
answered `UNKNOWN_TYPE` by an older agent makes check `agent` red; nothing else is sent.

| Type (field) | Node | Grant | Purpose | Result the central uses |
| --- | --- | --- | --- | --- |
| `migration.check` (400) | arrival, old | – | read-only probes: ports (protocol, host IP, port) free on the host; parent interfaces present and the host's interface names; free bytes for the Docker root dir and for given paths; state of given bind targets (`absent`, `empty`, `non_empty`, `system`); registry pullability of the definition's images without pulling (references taken from a given metadata snapshot when one exists); on the old node, sizes of given volumes and binds of the stack | per-item states, sizes, interface names; never file names inside paths |
| `backup.hot` (401, `BackupParams`) | old | write | stage 6 backup that stops nothing and starts nothing; refused for a held stack | `BackupResult` (`stack_touched = false`) |
| `backup.held` (402, `BackupParams` + `hold_operation_id`) | old | write | backup of a stack held by that `RELOCATE` hold: refuses when the hold is not active or a container of the key runs; starts nothing; the downtime limit cancels it | `BackupResult` |
| `image.export` (403) | old | write | saves the given image ids (each used by a container of the stack in the agent's own inventory) into the repository as one snapshot, `fw-kind=image` | snapshot id, per image: id, tags, bytes |
| `image.import` (404) | arrival | read | loads the images of that snapshot; idempotent (present image ids are skipped) | per image: loaded, already present, failed |
| `stack.remove` (405) | old (D), arrival (rollback, leftovers) | – | removes the containers of a key held by the given `RELOCATE` hold or with no running container; optionally the given volumes (each used only by containers of the key, or by none, and labelled for the project or this migration) and the project's networks; never bind folders, external networks or images | removed, kept with a reason (`in_use_outside`, `not_found`) |

Unchanged reuse: `inventory`, `read_definition`, `restore.volume.create`,
`restore.network.create`, `restore.data`, `restore.images.check`, `restore.stack.check`,
`restore.stack.recreate`, `stack.stop`, `stack.start`.

Grants (stage 5): read for `image.import`, `restore.data`, `restore.images.check`,
`restore.stack.check`, `restore.stack.recreate` on the arrival node (stage 5 point 19 allows a node
that is not the stack's); write for `backup.hot`, `backup.held`, `image.export` and the stage 6
backups on the stack's current node only (before C6 the old node; for the copy before a return the
new node, which is then the stack's node). `migration.check` and `stack.remove` join the list of
types refused a grant. `expires_at` as stage 10 point 4.

## Locks and other work

- A stretch takes all its locks in one transaction when it leaves `waiting`, as the restore
  parent: nodes exclusive (one long operation per node, specification), repository shared
  (excludes prune and check, stage 6/9). Children run under them (stage 10 point 2). A queued
  stretch waits at most 12 h, then `skipped` (`queue_expired`), and the migration keeps its state
  with the failure shown.
- Between stretches nothing is locked; backups and rounds run on the stack's current node. While
  a stretch runs, "back up now" answers 409 `migration_in_progress` and rounds skip the stack
  (`stack_busy`).
- Maintenance never runs during a stretch (shared lock) and may run between stretches; the copies
  it must keep are protected by retention (point 29).
- Node revoke or delete during an open migration is allowed (security first): before C6 the
  migration goes to its failure path (children to that node end as stage 6 says), after C6 the
  remnant stays a claim and "Close without removing" is offered.

## Portainer

Calls (central, `portainer/` client of stage 4, instance TLS and API key):

- `GET /api/stacks` (checks, before each create, adoption);
- `POST /api/stacks/create/standalone/string?endpointId=` (C4; existing
  `create_standalone_string_stack`);
- `GET /api/stacks/{id}` (deployment wait, `Status`);
- `DELETE /api/stacks/{id}?endpointId=` (rollback and return on the arrival node; phase D on the
  old node) — new client method `delete_stack`; Verified 2;
- `GET /api/endpoints/{id}` for `PublicURL` (reminder, point 32).

Portainer's own stop is never used (Verified 4). Portainer answers are never forwarded as text:
HTTP status and a message key only. Portainer's own "migrate stack" function is not used: it does
not move volume data (specification note).

## Alerts (stage 7)

| Event | When | Severity, kind |
| --- | --- | --- |
| `migration_rolled_back` (new; not in the specification's table, default adopted) | a switch rolled back and the stack runs on the old node again | high, one-shot, key `migration:<id>` |
| `stack_not_restarted` (variant `migration`) | `rollback_blocked`, `origin_not_healthy`, "start anyway" not healthy | critical, lasting, key `stack:<id>` |
| `stack_restarted` | closes the above after a healthy start | – |
| `migration_waiting` (existing) | `switched` 7 days without confirmation | low, lasting |
| `stack_running_on_left_node` (existing) | a remnant on the old node found running and stopped again | high, one-shot |
| `operation_unknown` (existing worker) | a child unknown for an hour | high |

Messages carry stack, nodes, what happened and the link to the migration page; never definitions,
values or log lines. New texts in the en and it catalogs and in `notify/catalog.json`.

## Audit

Rows with ids and names only: `migration.plan`, `migration.start` (target, items count, switch
mode, accepted warnings), `migration.switch`, `migration.cancel`, `migration.rolled_back`
(system), `stack.node_change` (reason `migration` / `migration_return`), `migration.return`,
`migration.confirm`, `migration.removed` (system: removed and kept object names),
`migration.close_without_removing`, `migration.leftovers_remove`, `migration.start_anyway`,
`migration.close_child`, `migration.remnant_stopped` (system).

## API (`/api/v1`)

| Method and path | Role | Notes |
| --- | --- | --- |
| `GET /migrations?stack_id=&state=&cursor=` | all | list |
| `GET /migrations/{id}` | all | plan, checks, ledger, steps, children, result, reminder |
| `GET /migrations/targets?stack_id=` | admin | nodes with eligibility (connected, Portainer linked, architecture, agent support) |
| `POST /migrations` | admin | `{stack_id, target_node_id, items?, interface_map?, switch_mode?}` → 201 `{migration_id}`; checks start |
| `PATCH /migrations/{id}` | admin | items, interface map, switch mode, route; `draft`/`ready` only; affected checks rerun |
| `POST /migrations/{id}/check` | admin | all checks again |
| `POST /migrations/{id}/start` | admin, step-up, name | `{name, accept_warnings, switch_mode}` → 202; 409 `checks_red`, `preflight_stale`, `unconfirmed`, `migration_open`, `restore_in_progress`, `outcome_unknown`, `recovery_hold` |
| `POST /migrations/{id}/precopy` | admin | run the pre-copy again (`precopy` after a failure, or `precopied`) |
| `POST /migrations/{id}/switch` | admin, step-up, name | from `precopied` |
| `POST /migrations/{id}/cancel` | admin | point 27 |
| `POST /migrations/{id}/portainer-retry` | admin | while C4 waits for Portainer, or a removal waits |
| `POST /migrations/{id}/return` | admin, step-up, name | `{name, copy_first}` from `switched` before `confirmed_at` |
| `POST /migrations/{id}/confirm` | admin, step-up, name | phase D |
| `POST /migrations/{id}/close-without-removing` | admin, step-up, name | `removing` with the old node away |
| `POST /migrations/{id}/retry-removal` | admin | after a failed removal stretch |
| `POST /migrations/{id}/start-anyway` | admin, step-up, name | from `blocked` (stage 10 point 57 rules) |
| `POST /migrations/{id}/leftovers/remove` | admin, step-up, name | final states with ledger objects on the arrival node |
| `POST /migrations/{id}/children/{op}/close` | admin, step-up, name | an unknown child, then the failure path of its step |
| `GET /stacks/{id}/migration` | all | the open migration of the stack, if any |

Errors follow stage 2: message key and safe parameters. Restores: `POST /restores` and `start`
answer 409 `migration_open`; destination changes the same.

## Data model – Alembic revision 0013

Made with `./dev py-migration` (down revision 0012), tested up and down on SQLite and
PostgreSQL on a populated database. Every row expires with its operations (180 days) once final,
except history and claims.

- **`stack_migrations`** (new; model in `db/models_migration.py`; never named `migrations`, which
  is Alembic's package):
  - plan: id (uuid7), state, stack_id, origin_node_id, target_node_id, created_by, created_at,
    expires_at (draft 24 h), items (JSON: kind, source, included), interface_map (JSON:
    parent → arrival interface), switch_mode, recreate_route, route_reason, expected_key,
    accepted_warnings (JSON), preflight (JSON, safe), preflight_at, generation, retry_of;
  - run: source_copy_id, hot_copy_id, final_copy_id, image_copy_id, precopy_operation_id,
    switch_operation_id, return_operation_id, removal_operation_id, step, phase
    (`waiting_portainer` | null), phase_until, stop_operation_id (C1 hold), arrival_stop_id,
    origin_action, previous_policies (JSON, names only), stopped_containers (JSON),
    origin_portainer_stack_id, origin_portainer_instance_id, portainer_stack_id_created,
    portainer_create_sent_at, recreated_key, first_stop_at, switched_at, downtime_ms,
    confirmed_at, closed_at, last_failure (code), arrival_objects (JSON ledger), removed (JSON:
    removed and kept names), result (JSON, safe);
  - index `uq_stack_migrations_open` on `stack_id` where state not in (`closed`, `returned`,
    `cancelled`, `failed`, `discarded`).
- **`operations`:** add `migration_id` (nullable, indexed). Type `migration` is the parent; the
  new child types are listed above.
- **`backup_copies`:** add `migration_id` (nullable), `hot` (bool, default false) and
  `image_refs` (JSON, image copies only). Check: `hot` only with kind `migration`.
- **`stack_key_claims`:** add `migration_id` (nullable); `closed_reason` gains `removed`.
- **`stack_node_history.reason`:** values `migration`, `migration_return` (no schema change).
- Never stored: definition text, environment values, passwords.

## Catalog copy (stage 11)

`stack_migrations` and the new columns are exported (not in `EXCLUDED_TABLES`). A catalog copy is
requested (the stage 11 "configuration changed" trigger) when the reserved claim is written, at
C6, at the return's switch back, at confirmation and at the end of the removal, so a rebuilt
central knows on which node the stack lives. A rebuilt central applies point 34.

## Web contract (for the phase 2 web design)

Pages and one navigation entry only (the shell is restyled on another branch):

- navigation: "Migration" in the Work group after "Restore" (default adopted; the 16 Dec
  navigation decision lists the groups, not this entry);
- `/migrations` (list), `/stacks/:id/migrate` (wizard: target, items and interface map, checks
  with accept ticks, confirm with switch mode, typed name, step-up), `/migrations/:id` (progress:
  phase, steps, children, downtime, ledger, reminder, actions per state);
- the stack page shows the open migration and the remnant block of stage 10;
- every string under `migration` in en and it; each state as text plus icon.

## Timeouts

| What | Value |
| --- | --- |
| Draft | 24 h |
| Check results | 30 min |
| Child delivery deadline | send + 5 min (stage 6) |
| `migration.check` | 10 min |
| `backup.hot` | 24 h (restic) |
| `backup.held` | the stack's downtime limit (point 21) |
| Final copy metadata | 10 min |
| `image.export`, `image.import` | 60 min |
| `restore.data` | 24 h (B), 24 h agent maximum (C; the downtime shows) |
| Portainer deployment wait | 5 min |
| Portainer unreachable during C4 | 30 min, retry every 2 min |
| Portainer unreachable during removal | 24 h, retry every 2 min |
| Queued stretch | 12 h |
| Reminder | 7 days after `switched_at` |

## Tests

- **Python unit** (SQLite and PostgreSQL): every check at each level (fixtures for inventories,
  `migration.check` results, Portainer lists); the ledger rules (own targets green, earlier
  attempt yellow, overwrite only on ledger items); source choice (24 h, database never hot, no
  copy → cold copy); lifecycle transitions and every row of the failure table with fake children;
  rollback gates (no old-node start while an arrival child is unknown or the arrival stop did not
  succeed); the switch transaction (same stack id, repository, rounds; history row; claims);
  return and its gate (refused with the arrival node away); confirm gate and `confirmed_at`
  before any delete; removal never sent before confirmation; central restart per state (point
  33); recovery hold (point 34); locks (two migrations on overlapping nodes, one waits; rounds
  skip only during stretches); retention (`hot`, `migration_pending`, image copies, forget
  requested at close); grants per child type; step-up spent only on accepted requests; leak test
  (definition text and values never in logs, audit, alerts, the row or API answers); Alembic
  0012 ↔ 0013.
- **E2E** (`./dev e2e`, two dind nodes with their agents and Portainer CE at the harness's
  version, both nodes as environments of one instance — Verified 1; objects prefixed with the
  branch name):
  - M1: a stack with a database service and a named volume; data hashes (stage 10 P12 checker)
    on the old node at C1 equal those on the arrival node after C6; no copy with `hot = true`;
  - M2: a stack with a fixed address on a macvlan network whose parent is each dind's interface;
    the test samples both engines every second and fails if two containers with that address run
    at once (feasibility of macvlan between two dind nodes to confirm at build);
  - M3: a container publishing the stack's port on the arrival node: `ports` red, start refused,
    the stack's `StartedAt` unchanged;
  - M4: an image whose entrypoint exits on the arrival node only (or a Portainer create made to
    fail): rollback, the stack healthy on the old node, `migration_rolled_back` raised;
  - M5: after C6, restart the old node's dind daemon: the old containers stay `exited`, policy
    `no`;
  - M6: an image built on the old node only (not pullable): copied, the stack starts on arrival;
  - M7: after C6, "back up now" and a round run on the arrival node into the same repository with
    the final copy as parent; history shows both nodes;
  - M8: before confirm, the old node's containers, volumes and Portainer stack still exist;
    after confirm they are removed and the bind folder kept.

## Integration points

- **Agent design (phase 2):** the six types above; `BackupParams.hold_operation_id`; the image
  snapshot layout; `migration.check`'s parameter validation (the specification forbids free
  paths and images chosen by the central: the agent should validate bind paths and image
  references against a metadata snapshot or its own rules, to agree there).
- **Stage 10:** reused as listed; the restore wizard and `create_plan` refuse with
  `migration_open`; mode 3 restores may use image copies through `image.import` (stage 10 point
  23 said phase 1 lacked it).
- **Stage 6:** parent choice skips hot copies; `copy_kind = migration` and `image` written; 409
  `migration_in_progress`.
- **Stage 8:** no change (the `stack_busy` skip already covers type `migration`).
- **Stage 9:** `record_of` fills `hot` and `migration_pending`; image copy rule; `copies_in_use`
  includes a migration's source copy while a stretch runs.
- **Stage 11:** exports and triggers above; inherited migrations under the hold.
- **Destination change:** mutual exclusion (point 3).

## Open technical points

1. `PublicURL` of a Portainer environment for the reminder is not verified on 2.39.x and 2.45.x.
2. Compose adoption of a volume with an extra Ferryway label (`io.ferryway.migration`) next to
   the Compose labels: stage 0 C6 tested the Compose labels only. Build test; without it the label
   moves to the ledger alone.
3. How `migration.check` probes host ports without host networking for the agent (a short-lived
   service container on the host network that binds and releases) belongs to the agent design.
4. A real host reboot is not tested for M5 (dind daemon restart instead), as stage 10 open point 7.
5. macvlan between two dind nodes in the e2e harness (M2) may need a shared bridge as parent.
6. Phase D removes anonymous volumes of the stack: the agent must tell them apart from anonymous
   volumes of other containers (inventory mounts).

## Owner questions (defaults adopted)

In Italian, short; each default is already in force in this design.

1. **Stack con database senza nessuna copia a freddo.** Default: nella precopia si fa un backup
   normale con fermo (come un backup del giro), dopo un avviso giallo da accettare.
2. **Passaggio (fase C) subito dopo la precopia o al clic.** Default: al clic, con nome digitato e
   codice 2FA; nella procedura si può scegliere «subito dopo la precopia».
3. **Tempo massimo di fermo nel passaggio.** Default: vale il limite dello stack per la copia
   finale; se lo supera, ritorno indietro automatico e stack riacceso sul vecchio nodo.
4. **Stack non esprimibile come stack Portainer** (più file Compose, `env_file`, percorsi
   relativi, `build`, container singolo). Default: lo ricrea l'agente, con avviso giallo da
   accettare. Alternativa: rifiutare la migrazione.
5. **Cosa resta sul vecchio nodo dopo la conferma.** Default: si eliminano stack Portainer,
   container, volumi e reti del progetto; restano cartelle in bind, reti esterne, immagini e la
   cartella del Compose.
6. **Margine di spazio su disco.** Default: 10 % in più, minimo 1 GiB.
7. **Copie a caldo se la migrazione fallisce o si annulla.** Default: spariscono quando la
   migrazione si chiude, con qualsiasi esito.
8. **Promemoria dei 7 giorni.** Default: un solo avviso, aperto finché non si conferma o si torna
   indietro; non si ripete.
9. **Nuove migrazioni durante la sospensione dopo un recupero.** Default: rifiutate, come conferma
   e passaggio; «torna al vecchio nodo» resta permesso.
10. **Copia finale a freddo dopo la conferma.** Default: segue le regole normali di conservazione
    (non è una copia del giro, quindi di solito va via alla pulizia successiva).
11. **Copie delle immagini.** Default: si tiene la copia più recente di ogni immagine ancora usata
    dallo stack; le altre vanno via con la pulizia.
12. **Volumi e cartelle esclusi dai backup.** Default: la migrazione li copia comunque (stack
    completo); nella procedura si possono togliere uno per uno.
13. **Stack spento al momento della migrazione.** Default: si può migrare con avviso giallo; sul
    nuovo nodo lo stack viene creato e acceso.
14. **Ripristini durante una migrazione aperta**, anche in attesa di conferma. Default: rifiutati
    finché non si conferma o si torna indietro.
15. **Copia dei dati del nuovo nodo prima di «torna al vecchio nodo».** Default: sì, attiva di
    serie (i dati scritti dopo il passaggio restano ripristinabili dal repository).
16. **Nuovo avviso `migration_rolled_back`** (ritorno indietro automatico), non presente nella
    tabella degli eventi. Default: aggiunto, gravità alta.
17. **Portainer irraggiungibile al passo C4.** Default: si aspetta al massimo 30 minuti (lo stack
    è fermo), poi ritorno indietro automatico.
18. **Voce di menu «Migrazione»** nel gruppo Lavoro, dopo Ripristino. Default: aggiunta.
