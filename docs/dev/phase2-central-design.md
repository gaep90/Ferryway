# Phase 2 design – stack migration (central)

> **Superseded in part by `docs/dev/phase2-design.md`** (the single phase 2 contract: names,
> field numbers, check ids, API, data model). Where they differ, that document wins; its
> "Decisions" P1–P34 list what changed here. This document stays as rationale and evidence.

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
typed name and roles; audit; alerts; API; data model and Alembic revision; catalog copy;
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
   a run never waits for a person; a migration waits for one twice (the switch, which always
   starts on the user's click, and the confirmation of phase D, open-ended). So:
   - the row `stack_migrations` holds the whole lifecycle (`state`, below; state names follow the
     phase 2 web design);
   - each active stretch is one parent operation, type `migration.precopy`, `migration.switch`,
     `migration.return` or `migration.cleanup`, with children exactly as the stage 10 restore
     parent (point 1), holding its locks only while it runs;
   - between stretches no lock is held, and the stack works normally on the node it is on
     (backups and rounds included, M7).
   Stage 8 skips a stack with an active long operation as `stack_busy` (`LONG_STACK_TYPES`, which
   today holds `migration`: it becomes the four parent types), so rounds skip it only while a
   stretch runs, never while the migration waits for the switch or the confirmation.
2. **The parent types `migration.*` are central-side,** excluded from the per-node dispatcher and
   from the stage 6 startup rule by its type, exactly as the `restore` parent (stage 10 point
   36). Its `node_id` is the arrival node (Activity filters), `migration_id` links it.
3. **One open migration per stack,** by a partial unique index on `stack_migrations(stack_id)`
   over the non-final states. A migration excludes, both ways:
   - an open restore of the stack (`restore_in_progress` / `migration_open`): restores are
     refused while the migration is not final, also in `pending_confirmation` (default adopted: a restore on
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
   and bind folders, creates networks and loads images. Checks `names` and `binds` (the
   specification's rows "Nomi" and "Cartelle in bind") are red for non-empty objects with the stack's names; without a record, a migration would block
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
8. **The final cold copy is incremental on the last copy made with the stack stopped** (changed on
   23 Dec: it was the pre-copy, hot or cold). A hot snapshot is never a parent: a write through a
   memory map may leave a file's dates as they were, and restic would keep the content it read
   while the stack ran (STATUS.md, "Two-pass backup"). When point 38 says so the node reads every
   file (`--force`): only differences are uploaded, but the stack is down for the whole reading.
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
    - every start on the other side (rollback, "back to the old node", "start on the old node anyway") waits
      for the stage 10 gate: an arrival `stack.stop{RELOCATE}` that succeeded (or answered
      `STACK_UNKNOWN`) and no arrival child in `sent`, `running` or `unknown`.
14. **macvlan and ipvlan networks** (proof M2). The check compares the parent interface with the
    arrival node's interfaces (`migration.check`). Missing parent: red, with the list of the
    arrival node's interfaces; the user picks one (choice `macvlan_parents`, specification "Ferryway asks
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
17. **Items.** Every volume and bind folder of the stack is migrated, also those excluded from
    backups (a migration moves the stack "complete", specification); there is no per-item choice
    in the first version (default adopted, owner question). Items excluded from backups are
    listed in the checks (green, informative).
18. **Disk space.** `migration.check` reports the free bytes of the filesystem holding the
    arrival Docker root directory and of each bind target (its nearest existing ancestor).
    Needed bytes per filesystem: the item sizes (manifest `regular_file_bytes` of the newest copy;
    for an item not in any copy, the size `migration.check` measures on the old node) plus the
    images to copy (inventory `size_bytes`), plus a margin of 10 % with a minimum of 1 GiB
    (default adopted). Not covered: red. Free space that cannot be measured: yellow
    (`disk_unknown`, to accept), as in the web design.
19. **Ports** (proof M3). A published port of the stack's definition conflicts with:
    - a port published by a container on the arrival node (inventory `PublishedPort`), or
    - a port in use on the arrival host as `migration.check` probes it (processes outside
      Docker);
    with the same protocol and port when either host IP is unspecified (`0.0.0.0`, `::`, empty)
    or both are equal. A conflict is red. The stack is never touched by the checks.
20. **Switch timing.** The switch starts only on the user's click (default adopted, as the web
    design): the migration waits in `precopied`, and the switch, which stops the stack, asks for
    the typed name and step-up. On reaching `precopied` the central runs the checks again
    (`switch_checking`, then back to `precopied` with changed rows marked), and C0 repeats the
    fast ones when the switch starts (`checks_failed` on a new red). There is no expiry in
    `precopied`; a pre-copy older than 24 h at the switch is offered "Pre-copy again", not
    required (default adopted).
21. **Downtime during the switch.**
    - The stack's downtime limit (owner decision of 10 Dec, for backups) applies to the final
      copy C2: past it the copy is cancelled and the rollback runs, the stack restarts on the old
      node (default adopted).
    - C3 is not as short as the differences: with `--overwrite always` restic verifies the
      content of every existing file and downloads only what mismatches (Verified 6), so C3
      reads every file on the arrival node. Its duration grows with the total size; the download
      with the differences only. The page shows the downtime so far and an estimate of C3 (the
      duration of the pre-copy's data step, an upper bound). Whether `--overwrite if-changed`
      (size and mtime) is safe for C3 is an open point for the agent design.
    - The user can cancel from C1 to C3 and while C4 waits for Portainer (point 27): the
      rollback runs and the stack restarts on the old node.
22. **Automatic rollback before C6** (specification "ritorno indietro"), in the specification's
    order:
    1. arrival `stack.stop{RELOCATE, policy no}` for the expected key (or the recreated key), the
       gate of point 13 (`STACK_UNKNOWN` counts as done); skipped when nothing was sent to the
       arrival node as a stack (failures at C2 and C3: no arrival child is open, no container of
       the key exists there);
    2. the stack created on the arrival node is removed: Portainer `DELETE` (Verified 2:
       containers removed, volumes kept), or the agent's `stack.remove` without volumes on the
       agent route. A removal that fails is listed and does not block step 3, since step 1
       already holds the gate;
    3. the old stack's policies are put back and it is started (`stack.start{HELD}`) only when it
       was running at C1; otherwise only the policies are put back;
    4. volumes and bind folders filled on the arrival node stay (ledger), for a faster retry;
    5. the alert `migration_rolled_back` (high, one-shot, new) goes out;
    6. states `rolling_back`, then `rolled_back` with `failure_step` and `failure_reason`,
       offering "Switch again", "Pre-copy again" and "Cancel the migration".
    When the gate cannot be satisfied, the migration goes to `rollback_failed` (stack down on both
    nodes, critical `stack_not_restarted`, actions as stage 10 `rollback_blocked`: "Retry the stop
    on the arrival node", which leads back to this list, and "Start on the old node anyway").
    The stage 10 exception (switch anyway when the origin was not running, point 29) does not
    apply: a migration always rolls back before C6. When the stack was stopped before the
    migration, the rollback leaves it stopped on the old node.
23. **The switch transaction (C6)** is the stage 10 point 14 transaction with reason `migration`:
    node, key and Portainer link of the `Stack` row change; a `stack_node_history` row; the
    reserved arrival claim becomes the stack's key; the old key becomes a `remnant` claim with
    `migration_id`; waiting operations of the stack move; audit `stack.node_change`. The same
    transaction sets the migration to `pending_confirmation` (`switched_at`) and stores the old node's
    Portainer stack id (`origin_portainer_stack_id`) for a return or for phase D. Repository,
    destination, rounds, copies, definition versions and history stay on the same row (M7).
24. **Phase D only after the user's confirmation, gated.** `POST .../confirm` (typed name,
    step-up) is accepted when:
    - the migration is `pending_confirmation`;
    - a fresh inventory (at most 3 minutes, requested by the call) of the arrival node shows the
      stack's containers running, and healthy where they have a healthcheck (`arrival_not_running`
      otherwise);
    - when the old node is connected, a fresh inventory of it shows no running container of the
      old key (`remnant_running` otherwise; the stage 10 point 31 stop handles it, then the user
      confirms again);
    - no child of the migration is `unknown`.
    The call writes `confirmed_at` before anything is deleted: from then on "back to the old
    node" is refused and a central restart resumes the cleanup. When the old node is not
    connected, the cleanup waits for it (state `cleaning`, page "waiting for <node>"). "Close
    without cleaning up" (typed name, step-up; offered only when the old node is revoked,
    deleted or unreachable for more than a day, as the web design) leaves the remnant claim
    open, as stage 10's remnants.
25. **What phase D removes on the old node** (specification: "stack, containers and volumes"):
    the old Portainer stack (Portainer `DELETE`, Verified 2), then the agent's `stack.remove`:
    the stack's containers, the volumes the stack used there (named, also anonymous) when no
    container outside the stack uses them, and the project networks Compose created for it.
    Kept (default adopted, owner question): bind folders, external networks (other stacks may use
    them), images, the Compose working directory. The page lists what was kept.
26. **"Back to the old node"** (specification), allowed from `pending_confirmation` until
    `confirmed_at`, typed name and step-up, with the warning that data written on the new node
    since the switch will not be on the old one. Refused while the central is held (point 34).
    **Replaced** by the owner's decision of 17 Dec: the data come back. The sequence, the way back
    and the exit when the new node is lost are in `phase2-design.md`, "Back to the old node, with
    its data"; the steps and the table below are the first version, kept for its reasons.
    Steps:
    1. locks: both nodes, repository shared; recheck: both nodes connected (refused with
       `arrival_unreachable` / `origin_unreachable` otherwise, decision of 15 Dec), a fresh
       old-node inventory shows the old containers (`origin_gone` otherwise: nothing to start);
    2. optional copy of the new node's data first (a stage 6 backup on the new node, which is the
       stack's node, `copy_kind = migration`, request field `copy_first`, default on): the data
       written after the switch stay recoverable from the repository, nothing is copied back
       (default adopted; the web design has no such choice yet, to add at integration);
    3. new node `stack.stop{RELOCATE, policy no}` (the gate);
    4. identity switch back, in one transaction right after the stop succeeded (reason
       `migration_return`, Portainer link back to `origin_portainer_stack_id`; the new node's key
       becomes a `remnant` claim, the old key's remnant claim is closed `switched`). It comes
       before the start, so the start of step 5 is a start on the stack's current node and the
       rule of point 13 holds unchanged;
    5. old node `stack.start{HELD, hold = C1's stop, restore policies}`;
    6. removal of the stack created on the new node, volumes kept (as point 22);
    7. state `returned` (final), `migration_settled`. The ledger lists what remains on the new
       node, with "Remove what was prepared" (typed name, step-up), which runs a cleanup stretch
       there.

    | Failure | Behaviour | State after |
    | --- | --- | --- |
    | Recheck refused | nothing changed | `pending_confirmation` |
    | Copy of step 2 failed | stage 6 already restarted the stack on the new node | `pending_confirmation`, failure shown; "back" may be asked again without the copy |
    | Step 3 failed (`STOP`, `POLICY`, `JOURNAL`) | the agent restarted what it stopped | `pending_confirmation` |
    | Step 3 `unknown` | the stretch waits; admin close → critical `stack_not_restarted` (`stop_outcome_unknown`) and the stack stays on the new node | `pending_confirmation` |
    | Step 5 not healthy | the stack is on the old node (step 4 done); critical `stack_not_restarted` (`origin_not_healthy`) | `returned`, failure shown |
    | Step 5 `unknown` | the hold keeps the old stack as it is; resolved by Resync or admin close | `returning` until then |
    | Step 6 failed | listed for "Remove what was prepared" | `returned` |
27. **Cancel.** `POST .../cancel` (admin, no step-up: it is the safe direction; the central's
    `can.cancel` flag tells the web when it applies):
    - `checking`/`ready`/`switch_checking`: checks cancelled, `cancelled`;
    - during phase B: cancel the running child, then `cancelled`; nothing on the old node changed;
      objects on the arrival node stay in the ledger with "Remove what was prepared";
    - `precopied`, `rolled_back`: `cancelled`, as above;
    - `switching` from C1 to C3, and while C4 waits for Portainer: cancel the running child, then
      the rollback of point 22 (`cancelled` as failure reason, state `rolled_back`, then the user
      may cancel the migration);
    - `switching` once a create was sent to Portainer or the agent recreate runs: not
      cancellable until it is resolved (stage 10); after C6: not cancellable;
    - `rolling_back`, `rollback_failed`, `pending_confirmation` ("back" or "confirm"),
      `returning`, `cleaning`: not cancellable.
28. **Hot copies are never visible as copies of the stack:** not in copy pickers (restore wizard),
    not in the overview's "last copy", not a parent of regular backups (stage 6 parent choice skips
    `hot`). They are used only as the pre-copy source.
29. **Retention** (specification "Conservazione"; `retention/policy.py` already implements the
    rules; `maintenance/plan.py` passes `hot=False, migration_pending=False` today):
    - `record_of` sets `hot` from `backup_copies.hot` and `migration_pending` = the copy's
      migration is not final (not `closed`, `cancelled`, `returned` or `failed`);
    - hot copies never count and are kept only while pending; migration copies (the final cold
      copy, a cold copy of point 7, the copy before a return) are kept until the migration is
      final, then follow the ordinary rules (they are not regular copies, so they go unless a
      fallback rule keeps them);
    - when a migration becomes final, the central asks stage 9 for the forget step of that stack
      (`MaintenanceService.after_round([stack_id])`), so hot copies disappear at once
      (specification);
    - the copy chosen as pre-copy source is in `copies_in_use` until the migration is final;
    - image copies: see point 30.
30. **Image copies** (`copy_kind = image`). One data snapshot per export (tags `fw-stack`,
    `fw-op`, `fw-kind=image`), no metadata snapshot: the row is `ok` at once and lists the images
    (`image_refs`: id, tags, size; no other content). Kept: the newest image copy holding each
    image id that the stack's current definition still uses (specification: the image "stays
    available for a restore on another node"); older ones are forgotten by stage 9 (default
    adopted, owner question). Stage 9's orphan scan knows them by (repository, snapshot id).
31. **Seven-day reminder.** A sweep raises `migration_waiting` (stage 7, existing event, low,
    lasting, key `migration:<id>`) when a migration is `pending_confirmation` for 7 days without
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
    - C6 is one transaction: committed (`pending_confirmation`) or not;
    - after C6 (close steps): finished;
    - return and cleanup: resumed (both move toward a safe state; the gates hold);
    - the 7-day and 30-day sweeps and the waits for Portainer restart from the stored times.
34. **Recovery hold** (stage 11 Resolved 22). A rebuilt central may hold a stale catalog: the old
    central may have switched, returned or cleaned up since. So, while held:
    - no new migration, no pre-copy, no switch, no "back to the old node", no confirmation, no
      cleanup (`recovery_hold`, default adopted): each acts on nodes the old central may still
      drive, and "back" includes a backup, which stage 11 refuses while held;
    - an inherited migration with an open stretch ends that stretch `failed` (`recovery_hold`)
      with no step on the nodes; the row goes to `rollback_failed` when the old stack may be held
      stopped (C1 accepted before C6), otherwise keeps its state (`precopied`, `rolled_back` or
      `pending_confirmation`);
    - "start on the old node anyway" stays allowed from `rollback_failed`, with the stage 10
      gates (a fresh arrival inventory with nothing of the key running): it only brings a stopped
      stack back up;
    - after the confirmation of the hold, the usual actions are offered again.
35. **Step-up and typed name** (specification: migration asks for the 2FA code again):
    - the switch (also "Switch again"), "back to the old node", confirm, "start on the old node
      anyway", "Close without cleaning up" and the admin close of an unknown child ask for the
      typed stack name (body field `name`) and spend a step-up code in the transaction that
      accepts them; a refused request spends nothing (stage 6 point 25);
    - "Remove what was prepared" asks for the typed name, and the step-up too after a return
      (the volumes may then hold the only copy of data written after the switch);
    - the pre-copy needs the admin role and a plain confirmation (default adopted, as the web
      design: it changes nothing on the old node and creates on the arrival node only what the
      checks found absent); checks, `PATCH`, cancel and retry need the admin role only;
    - observers read every page and never act.
36. **Definitions stay secret** (stage 10 point 34): decrypted only in memory to plan and for the
    Portainer body; never in a log, audit row, alert, check parameter, ledger or API answer.
37. **Claims and abandoned migrations.**
    - The `reserved` claim written at the start of phase B stays while the migration is open
      (also in `precopied` and `rolled_back`, where nothing of the key runs on the arrival node);
      it becomes the stack's key at C6, and is closed `rolled_back` when the migration ends
      `cancelled` or `failed`. At a return the new node's key becomes a `remnant` (point 26).
    - A migration left in `ready`, `precopied` or `rolled_back` blocks restores and destination
      changes of the stack. A sweep cancels it after 30 days without an action (failure reason
      `expired`, audited; nothing on the old node changes and the stack runs there), and the
      page shows the date from the first day (default adopted). Checks not followed by a
      pre-copy within 24 h are cancelled the same way.
38. **The final copy's parent is fixed before the stop.** C2 uses the stage 6 parent
    (the newest live data snapshot of the stack, never a hot one: point 8), checked live in the
    same transaction. The stage
    6 probe refuses a parent that is gone, and that refusal would come after the stop.

    **When it reads every file** (owner's rule of 23 Dec: every copy of every stack is as safe as
    a backup; `migration/copies.py`, `final_full_check`; shown before the switch as
    `final_full_check` of the migration). First match:
    1. `option`: the stack's "Read everything again while stopped".
    2. `first_copy`: no live copy made with the stack stopped.
    3. The hot pre-copy, which reads every file, compared them with this same parent (the agent's
       code of the two-pass backup): `hidden_change` or `check_failed` when it says so.
    4. No such comparison (a database stack, a recent backup used as pre-copy, a newer backup, the
       way back): the parent counts by itself only when its own operation compared or read every
       file. A backup of an agent without the first pass did not: `not_compared`.
    5. That check (the hot pre-copy, or the parent) is older than 24 h: `not_compared`. A backup
       accepts what changes without a sign between its first pass and the stop, and that pass may
       last 24 h; a migration may wait for weeks. A new pre-copy or a backup removes the reason.

    The agent only gets `full_check`; the central keeps the reason (the node reports `option`).
    The way back follows the same rules with no hot pre-copy of its own.
39. **A migration starts only from a known content** (24 Dec, end-to-end run). A stack that changes node
    has no known containers, volumes or folders until that node's next inventory. "Try again" right
    after a return took an empty list: the checks found nothing wrong because they looked at nothing.
    `create` now asks for the inventory and waits; without an answer it refuses, `origin_unreachable`.

## Lifecycle

| `state` | Meaning | Operation running | Locks |
| --- | --- | --- | --- |
| `checking` | phase A checks running (`POST /migrations` creates the row in this state) | check children | per child |
| `ready` | checks done, valid 30 minutes | – | – |
| `precopying` | phase B | `migration.precopy` | both nodes, repository shared |
| `precopied` | B done; waits for the user's switch | – | – |
| `switch_checking` | checks run again before the switch | check children | per child |
| `switching` | phase C | `migration.switch` | both nodes, repository shared |
| `rolling_back` | the switch failed before C6; rollback running | `migration.switch` (step `rollback`) | as switching |
| `rolled_back` | the stack runs again on the old node; "Switch again", "Pre-copy again" or cancel | – | – |
| `rollback_failed` | a rollback gate cannot be satisfied; the stack may be down on both nodes | – | – |
| `pending_confirmation` | C6 done; old stack stopped and intact; waits for confirm or return | – | – |
| `returning` | "back to the old node" | `migration.return` | both nodes, repository shared |
| `cleaning` | phase D, after `confirmed_at` | `migration.cleanup` | old node |
| `closed` | final: cleanup done (or closed without cleaning up) | – | – |
| `returned` | final: back on the old node | – | – |
| `cancelled` | final: cancelled before C6, or expired (point 37) | – | – |
| `failed` | final, before C6: a pre-copy step failed, a node of the migration was revoked or deleted, or the stack deleted | – | – |

Transitions: `checking → ready → precopying → precopied → switch_checking → precopied →
switching → pending_confirmation → cleaning → closed`; `switching → rolling_back → rolled_back`
(then `switch_checking` or `precopying` again, or `cancelled`); `rolling_back → rollback_failed →
rolled_back` (after "Retry the stop on the arrival node" or "Start on the old node anyway");
`pending_confirmation → returning → returned`. A failed pre-copy step ends the migration `failed`
(as the web design); "Retry" makes a new plan with the same target and choices, which inherits
the ledger (`retry_of`, point 5), so the next pre-copy reuses what was filled. "Retry" is offered
from every final state.

The parent operation of a stretch has the stage 6 states and its own steps (`operation_steps`):

| Stretch | Steps |
| --- | --- |
| `migration.precopy` | `recheck`, `prepare` (networks, volumes), `source` (hot or cold copy, when needed), `data`, `images`, `close` |
| `migration.switch` | `recheck`, `definition`, `stop`, `final_copy`, `data`, `recreate`, `health`, `switch`, `rollback` (failure path only), `close` |
| `migration.return` | `recheck`, `copy` (optional), `stop_new`, `switch_back`, `start_old`, `remove_new`, `close` |
| `migration.cleanup` | `recheck`, `portainer`, `remove`, `close` |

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
| `items` | inventory | nothing to migrate and no definition | – (items excluded from backups are listed green: copied anyway) |
| `ports` | arrival inventory, `migration.check` | a published port taken (point 19) | the probe is not available for a port range |
| `networks` | inventories | an external network with the same name and other settings (driver, options, subnets, gateway, range, internal, IPv6, parent after the map), or a subnet taken there | same settings, other labels; only a subnet Docker had chosen is taken or differs (`new_subnet`, `other_subnet`: `phase2-design.md`) |
| `macvlan` | `migration.check` | a parent interface missing on the arrival node and no mapping chosen | – (a mapping chosen is green with a note) |
| `images` | `migration.check`, old inventory | an image neither pullable on the arrival node nor present on the old node | an image will be copied (must be accepted) |
| `architecture` | nodes | different | – |
| `disk` | `migration.check` | free space below need plus margin (point 18) | `disk_unknown`: free space could not be measured |
| `names` | arrival inventory, claims, Portainer | a stack, a container with one of the stack's container names, or a non-empty volume with one of its volume names exists on the arrival node, unless in the ledger (point 5); an open claim of another stack on the key; a Portainer stack of that name on the arrival environment | an empty volume with the name exists (adopted); ledger objects of an earlier attempt |
| `binds` | `migration.check` | a bind target exists and is not empty, unless in the ledger | a system-path bind source missing on the arrival node; ledger objects of an earlier attempt |
| `recreate` | definition, `restore.stack.check` on the agent route | `unsafe_setting`, `stack_exists` (stage 10) | agent route instead of Portainer (reason); definition drift flags of stage 4 (the definition is newer than the containers or moved) |

Agent checks used: `inventory` (both nodes), `migration.check` (arrival; origin for sizes of items
not in a copy), `restore.stack.check` (arrival, agent route only, with the newest copy's metadata
snapshot). Their results are stored in `preflight` with safe parameters only (names, paths,
ports, counts, sizes, interface names).

## Phase B – pre-copy

The stack keeps running on the old node. After `POST .../precopy` (admin, plain confirmation; refused while any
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
6. **Close:** `precopied`, the pre-copy's duration recorded; locks released; the checks run
   again (`switch_checking`, point 20).

A failure in B leaves the old stack untouched and running; the stretch and the migration end
`failed` with the step and reason; the page offers "Retry" (a new plan inheriting the ledger).
A central restart during B resumes it instead (point 33).

## Phase C – switch

1. **C0 recheck and definition** (stack still running): locks (both nodes, repository shared);
   fresh inventories (≤ 3 minutes) and the checks that can change (`nodes`, `stack_busy`,
   `ports`, `names`, `binds`, `networks`, `disk` by inventory only); `read_definition` on the old
   node (point 9); the parent of C2 (point 38). A new red: `checks_failed`, back to `precopied`
   with the new checks, nothing changed. A change that needs a new answer (a new yellow):
   `checks_stale`.
2. **C1 stop** (old node): `stack.stop{RELOCATE, set_restart_policy_no = true}`; previous
   policies stored; `origin_action` = `stopped` | `already_stopped`; `first_stop_at`.
3. **C2 final cold copy** (old node): `backup.held{hold = C1's id, parent of point 38}`,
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
| C0 red or stale | nothing changed | `precopied` (`checks_failed` / `checks_stale` / `definition_changed`) |
| C1 failed (`STOP`, `POLICY`, `JOURNAL`) | the agent already restarted what it stopped | `precopied` (`origin_stop_failed`) |
| C2 failed, timed out, over the downtime limit, or cancelled | rollback of point 22 without the arrival stop (nothing was created as a stack there) | `rolled_back` (`final_copy_failed`, `downtime_limit`, `cancelled`), alert `migration_rolled_back` |
| C2's copy not `ok` within 10 minutes (agent route) | as C2 failed | `rolled_back` (`final_copy_meta`) |
| C3 failed or cancelled | as C2 failed; arrival targets stay in the ledger | `rolled_back` (`data_failed`, `cancelled`) |
| C4 created nothing (refusal, Portainer `Status` 4, `stack_exists`, `unsafe_setting`) | point 22: arrival stop for the expected key (gate), removal, old node start | `rolled_back` (`recreate_failed`) |
| C4 Portainer unreachable | wait as stage 10 `waiting_portainer` (locks released, old stack held, retry every 2 minutes) at most 30 minutes (default adopted: shorter than a restore's 24 h because the stack is down; cancellable), then the C4 failure path | `rolled_back` (`portainer_unavailable`) |
| C5 not healthy | point 22: arrival stop (gate), arrival stack removed, old node start | `rolled_back` (`not_healthy`) |
| Arrival stop failed or `unknown` | old node not started; critical `stack_not_restarted` (variant `migration`, reason `rollback_blocked`) | `rollback_failed`; actions "Retry the stop on the arrival node", "Start on the old node anyway" (stage 10 point 57 rules) |
| Old node restart after rollback not healthy | critical `stack_not_restarted` (reason `origin_not_healthy`) | `rolled_back`, failure kept |
| A child `unknown` | parent waits; the hold keeps the old stack down | the path above once resolved (Resync or admin close) |

## Phase D – confirmation and removal

1. **Confirm** (point 24): `confirmed_at`, state `cleaning`, alert `migration_waiting` closed.
2. **Cleanup stretch** (`migration.cleanup`; old node lock exclusive; waits for the node to connect):
   - recheck: fresh old-node inventory; if a container of the old key runs, the stretch ends
     `failed` (`remnant_running`) without deleting anything: the stage 10 point 31 stop handles
     the container, and "Retry the cleanup" starts a new stretch with a new recheck;
   - `portainer`: `DELETE /api/stacks/{origin_portainer_stack_id}?endpointId=` when the old stack
     was a Portainer stack (Verified 2). Portainer unreachable: retry every 2 minutes for 24 h,
     then the stretch ends `failed` (`portainer_unavailable`) with "Retry the cleanup". A 404
     counts as done;
   - `remove`: `stack.remove{key, hold = C1's stop, volumes, networks}` (point 25). Volumes the
     agent finds used outside the stack are kept and listed (`in_use_outside`);
   - `close`: remnant claim closed (`removed`), the agent's relocate hold pruned with it, ledger
     and kept objects listed, state `closed`, forget step requested (point 29), catalog copy
     requested.

Nothing on the old node is deleted before `confirmed_at` (M8): `stack.remove` and Portainer
`DELETE` on the old node are sent only by the cleanup stretch, which exists only after the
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
  remnant stays a claim and "Close without cleaning up" is offered.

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
| `stack_not_restarted` (variant `migration`) | `rollback_blocked`, `origin_not_healthy`, "start on the old node anyway" not healthy | critical, lasting, key `stack:<id>` |
| `stack_restarted` | closes the above after a healthy start | – |
| `migration_waiting` (existing) | `pending_confirmation` 7 days without confirmation | low, lasting |
| `stack_running_on_left_node` (existing) | a remnant on the old node found running and stopped again | high, one-shot |
| `operation_unknown` (existing worker) | a child unknown for an hour | high |

Messages carry stack, nodes, what happened and the link to the migration page; never definitions,
values or log lines. New texts in the en and it catalogs and in `notify/catalog.json`.

## Audit

Rows with ids and names only: `migration.plan`, `migration.precopy` (target, accepted
warnings), `migration.switch`, `migration.cancel`, `migration.rolled_back`
(system), `stack.node_change` (reason `migration` / `migration_return`), `migration.return`,
`migration.confirm`, `migration.removed` (system: removed and kept object names),
`migration.close_without_cleanup`, `migration.remove_prepared`, `migration.start_origin`,
`migration.close_child`, `migration.remnant_stopped` (system).

## API (`/api/v1`)

| Method and path | Role | Notes |
| --- | --- | --- |
| `GET /migrations?stack_id=&open=&cursor=` | all | `MigrationSummary[]`, newest first |
| `GET /migrations/{id}` | all | `MigrationDetail` (web design): checks, choices, pre-copy, steps, children, downtime, failure step and reason, reminder addresses, `left` (old node), `prepared` (ledger), `can` flags computed by the central |
| `GET /migrations/targets?stack_id=` | admin | `{migratable: {ok, reason}, targets}`: connected, Portainer linked, architecture, agent support |
| `POST /migrations` | admin | `{stack_id, target_node_id}` → 201 `{migration_id}`; state `checking` |
| `PATCH /migrations/{id}` | admin | `{choices: {macvlan_parents?, accepted?, images_ack?}}`; in `ready`, `precopied`, `rolled_back`; affected checks rerun |
| `POST /migrations/{id}/check` | admin | all checks again |
| `POST /migrations/{id}/precopy` | admin | starts or repeats phase B (from `ready`, `precopied`, `rolled_back`, or a failed pre-copy) → 202 |
| `POST /migrations/{id}/switch` | admin, step-up, name | from `precopied` or `rolled_back`; 409 `checks_failed` with the new checks |
| `POST /migrations/{id}/cancel` | admin | point 27 |
| `POST /migrations/{id}/portainer-retry` | admin | while C4 or the cleanup waits for Portainer |
| `POST /migrations/{id}/return` | admin, step-up, name | `{name, copy_first}` from `pending_confirmation` |
| `POST /migrations/{id}/confirm` | admin, step-up, name | phase D |
| `POST /migrations/{id}/close` | admin, step-up, name | close without cleaning up (point 24) |
| `POST /migrations/{id}/retry-cleanup` | admin | after a failed cleanup stretch |
| `POST /migrations/{id}/start-origin` | admin, step-up, name | from `rollback_failed` (stage 10 point 57 rules) |
| `POST /migrations/{id}/remove-prepared` | admin, name (+ step-up after a return) | final states and `rolled_back` with ledger objects on the arrival node |
| `POST /migrations/{id}/retry` | admin | a new plan with the same target and choices → 201 `{migration_id}` |
| `POST /migrations/{id}/children/{op}/close` | admin, step-up, name | an unknown child, then the failure path of its step |

Also (web design contract): `GET /stacks/{id}` gains `migration: {id, state} | null`;
`GET /stacks/{id}/claims` rows gain `migration_id`; operation rows gain `migration_id`;
`GET /overview` gains `migrations: {pending, running, attention}`; the WebSocket event
`migration` carries the id only.

Error codes: `migration_open`, `stack_not_migratable`, `target_not_eligible`, `checks_failed`,
`checks_stale`, `warnings_not_accepted`, `macvlan_choice_missing`, `node_busy`, `round_running`,
`destination_change_running`, `recovery_hold`, `arrival_running`, `arrival_unreachable`,
`origin_unreachable`, `wrong_state`, `name_mismatch`, `outcome_unknown`, `restore_in_progress`.

Errors follow stage 2: message key and safe parameters. Restores: `POST /restores` and `start`
answer 409 `migration_open`; destination changes the same.

## Data model – Alembic revision `stack_migrations`

Made with `./dev py-migration`, tested up and down on SQLite and
PostgreSQL on a populated database. The operations of a final migration expire after 180 days;
its row stays (changed on 22 Dec: retention reads from it which copies count, `phase2-design.md`,
"Open points closed by the central").

- **`stack_migrations`** (new; model in `db/models_migration.py`; never named `migrations`, which
  is Alembic's package):
  - plan: id (uuid7), state, stack_id, origin_node_id, target_node_id, created_by, created_at,
    expires_at (24 h from the checks until a pre-copy starts), items (JSON: kind, source, size;
    computed), choices (JSON: `macvlan_parents` network → arrival interface, `accepted` check
    ids, `images_ack`), recreate_route, route_reason, expected_key, preflight (JSON, safe), preflight_at, generation, retry_of;
  - run: source_copy_id, hot_copy_id, final_copy_id, image_copy_id, precopy_operation_id,
    switch_operation_id, return_operation_id, cleanup_operation_id, step, phase
    (`waiting_portainer` | null), phase_until, stop_operation_id (C1 hold), arrival_stop_id,
    origin_action, previous_policies (JSON, names only), stopped_containers (JSON),
    origin_portainer_stack_id, origin_portainer_instance_id, portainer_stack_id_created,
    portainer_create_sent_at, recreated_key, first_stop_at, switched_at, downtime_ms,
    confirmed_at, confirmed_by, closed_at, failure_step, failure_reason, arrival_objects (JSON ledger), removed (JSON:
    removed and kept names), result (JSON, safe);
  - index `uq_stack_migrations_open` on `stack_id` where state not in (`closed`, `returned`,
    `cancelled`, `failed`).
- **`operations`:** add `migration_id` (nullable, indexed). The parent types are
  `migration.precopy`, `migration.switch`, `migration.return` and `migration.cleanup`; the new
  child types are listed under "Requested agent operations".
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
- `/migrations` (list), `/stacks/:id/migrate` (arrival node), `/migrations/:id` (checks with
  accept ticks and interface choice, pre-copy, switch with typed name and step-up, progress,
  confirmation; actions from the `can` flags);
- the stack page shows the open migration and the remnant block of stage 10;
- every string under `migration` in en and it; each state as text plus icon.

## Timeouts

| What | Value |
| --- | --- |
| Checks not followed by a pre-copy | 24 h, then `cancelled` (`expired`) |
| `ready`, `precopied`, `rolled_back` without an action | 30 days, then `cancelled` (`expired`) |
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
| Portainer unreachable during the cleanup | 24 h, retry every 2 min |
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
  up and down.
- **E2E** (`./dev e2e`, two dind nodes with their agents and Portainer CE at the harness's
  version, both nodes as environments of one instance — Verified 1; objects prefixed with the
  branch name):
  - M1: a stack with a database service and a named volume; data hashes (stage 10 P12 checker)
    on the old node at C1 equal those on the arrival node after C6; no copy with `hot = true`;
  - M2: a stack with a fixed address on a macvlan network whose parent is each dind's interface;
    the test samples both engines every second and fails if two containers with that address run
    at once (feasibility of macvlan between two dind nodes to confirm at build);
  - M3: a container publishing the stack's port on the arrival node: `ports` red, the pre-copy
    refused (`checks_failed`), the stack's `StartedAt` unchanged;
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
- **Stage 8:** `LONG_STACK_TYPES` lists the four parent types `migration.*` instead of
  `migration`; the `stack_busy` skip is otherwise unchanged (point 1).
- **Stage 9:** `record_of` fills `hot` and `migration_pending`; image copy rule; `copies_in_use`
  includes a migration's source copy while a stretch runs.
- **Stage 11:** exports and triggers above; inherited migrations under the hold.
- **Destination change:** mutual exclusion (point 3).
- **Phase 2 web design** (`docs/dev/phase2-web-design.md` on its branch): states, endpoints,
  choices, `can` flags, error codes and the step-up placement are aligned with it. Differences to
  settle at integration: the web lists child operation types with new names
  (`migration.copy.hot`, `migration.volume.create`, `migration.data`, `migration.images.save`,
  ...), while the central reuses the existing agent types (`restore.volume.create`,
  `restore.data`, `stack.stop`, ...) and adds the six of "Requested agent operations"; the
  Activity texts follow the central's types. The web has no `copy_first` choice on "back to the
  old node" (owner question 17), and shows no cancel during the switch, while the central allows
  it from C1 to C3 and during the Portainer wait (`can.cancel`, owner question 23). A failed
  pre-copy is `failed` with "Retry" in both designs.

## Open technical points

1. `PublicURL` of a Portainer environment for the reminder is not verified on 2.39.x and 2.45.x.
2. Compose adoption of a volume with an extra Ferryway label (`io.ferryway.migration`) next to
   the Compose labels: stage 0 C6 tested the Compose labels only. Build test; without it the label
   moves to the ledger alone.
3. How `migration.check` probes host ports without host networking for the agent (a short-lived
   service container on the host network that binds and releases) belongs to the agent design.
4. A real host reboot is not tested for M5 (dind daemon restart instead), as stage 10 open point 7.
5. macvlan between two dind nodes in the e2e harness (M2) may need a shared bridge as parent.
6. `restic restore --overwrite if-changed` for C3 would skip reading files whose size and mtime
   match (Verified 6), shortening the downtime; it would also miss a change that kept both. Left
   to the agent design with a test; the default stays `always`.
7. Phase D removes anonymous volumes of the stack: the agent must tell them apart from anonymous
   volumes of other containers (inventory mounts).

## Owner questions (defaults adopted)

In Italian, short; each default is already in force in this design. Questions 2, 3, 5, 9, 12,
15 and 18 coincide with the phase 2 web design's (same defaults).

1. **Stack con database senza nessuna copia a freddo.** Default: nella precopia si fa un backup
   normale con fermo (come un backup del giro), dopo un avviso giallo da accettare.
2. **Passaggio (fase C) solo a mano.** Default: parte quando l'utente preme «Passa», dopo la
   precopia, con nome dello stack e codice 2FA; nessun passaggio automatico a fine precopia.
3. **2FA alla precopia.** Default: no; la precopia chiede solo una conferma semplice (non tocca il
   vecchio nodo e sul nuovo crea solo ciò che i controlli hanno trovato assente). 2FA e nome al
   passaggio, al ritorno, alla conferma finale.
4. **Tempo massimo di fermo nel passaggio.** Default: vale il limite dello stack per la copia
   finale; se lo supera, ritorno indietro automatico e stack riacceso sul vecchio nodo.
5. **Precopia più vecchia di 24 ore al momento del passaggio.** Default: si propone «Rifai la
   precopia», senza obbligo (la copia finale porta comunque tutte le differenze).
6. **Stack non esprimibile come stack Portainer** (più file Compose, `env_file`, percorsi
   relativi, `build`, container singolo). Default: lo ricrea l'agente, con avviso giallo da
   accettare. Alternativa: rifiutare la migrazione.
7. **Cosa resta sul vecchio nodo dopo la conferma.** Default: si eliminano stack Portainer,
   container, volumi e reti del progetto; restano cartelle in bind, reti esterne, immagini e la
   cartella del Compose (elencati, da togliere a mano).
8. **Margine di spazio su disco.** Default: 10 % in più, minimo 1 GiB; spazio non misurabile =
   giallo da accettare.
9. **Copie a caldo se la migrazione fallisce o si annulla.** Default: spariscono quando la
   migrazione si chiude, con qualsiasi esito.
10. **Promemoria dei 7 giorni.** Default: un solo avviso, aperto finché non si conferma o si torna
    indietro; non si ripete.
11. **Migrazioni durante la sospensione dopo un recupero.** Default: rifiutate nuove migrazioni,
    precopia, passaggio, «torna al vecchio nodo», conferma e pulizia (il catalogo può essere
    vecchio); resta solo «avvia comunque sul vecchio nodo» dopo un ritorno indietro bloccato.
12. **Copia finale a freddo dopo la conferma.** Default: segue le regole normali di conservazione
    (non è una copia del giro, quindi di solito va via alla pulizia successiva).
13. **Copie delle immagini.** Default: si tiene la copia più recente di ogni immagine ancora usata
    dallo stack; le altre vanno via con la pulizia.
14. **Volumi e cartelle esclusi dai backup.** Default: la migrazione li copia comunque (stack
    completo), senza scelta per singolo elemento nella prima versione.
15. **Stack spento al momento della migrazione.** Default: si può migrare con avviso giallo; sul
    nuovo nodo lo stack viene creato e acceso.
16. **Ripristini durante una migrazione aperta**, anche in attesa di conferma. Default: rifiutati
    finché non si conferma o si torna indietro.
17. **Copia dei dati del nuovo nodo prima di «torna al vecchio nodo».** Default: sì, attiva di
    serie (i dati scritti dopo il passaggio restano ripristinabili dal repository; nulla torna
    indietro da solo). La proposta web per ora non ha questa scelta.
18. **Nuovo avviso `migration_rolled_back`** (ritorno indietro automatico), non presente nella
    tabella degli eventi. Default: aggiunto, gravità alta.
19. **Portainer irraggiungibile al passo C4.** Default: si aspetta al massimo 30 minuti (lo stack
    è fermo), poi ritorno indietro automatico.
20. **«Chiudi senza pulire»** quando il vecchio nodo è perso. Default: solo se il nodo è revocato,
    eliminato o irraggiungibile da più di un giorno; nome dello stack e 2FA.
21. **Voce di menu «Migrazione»** nel gruppo Lavoro, dopo Ripristino. Default: aggiunta.
22. **Migrazione abbandonata** (pronta, precopiata o tornata indietro, senza azioni). Default:
    annullata da sola dopo 30 giorni (lo stack resta acceso sul vecchio nodo; ripristini e cambi
    di destinazione tornano possibili).
23. **Annullare durante il passaggio.** Default: possibile fino alla copia finale e al ripristino
    sul nuovo nodo, e mentre si aspetta Portainer; dopo la creazione dello stack no. Annullare
    fa il ritorno indietro automatico. (La proposta web per ora non mostra «Annulla» durante il
    passaggio: il pulsante segue il flag `can.cancel` del centrale.)
