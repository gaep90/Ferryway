# Phase 2 design – stack migration (plan and contract)

This document is the single contract for phase 2. The three track designs stay as the rationale
and the evidence behind it:

- `docs/dev/phase2-agent-design.md`: agent operations, with the spikes in `spikes/phase2/`
  (M1–M6, Engine 28.0.4 and 29.10.0);
- `docs/dev/phase2-central-design.md`: lifecycle, phases A–D, failure tables, retention,
  recovery hold, with the Portainer spike `spikes/phase2/p2-portainer-names.sh`;
- `docs/dev/phase2-web-design.md`: wizard, entry points, texts (en, it), accessibility, tests.

Extended on 22 Dec by `docs/dev/phase2-portainer-design.md` (migration to and from nodes without
Portainer, moving a stack inside one Portainer, Git updates suspended during the switch, backup of
Portainer's configuration). Where the two differ, that document wins.

Where this document and a track design differ, **this document wins**. The decisions that
settle the differences are listed under "Decisions" (P1–P34), so each track can see what
changed in its own design.

Behaviour source: the specification, section "Migrazione" (phases A–D, rollback, single-node
guarantee, networks, images), the fixed agent operations of section "Agente", "Conservazione"
(migration copies kept until the confirmation), "Sicurezza" (step-up for migration), the
"Notifiche" event "migration waiting 7 days", and the phase 2 proofs. Every "Deciso" row of the
decision log is followed. The 1 Dec migration rows are listed in the central design's header.
"Proposta" text is refined here. Each refinement that is an owner choice is listed under
"Owner questions", with the default adopted.

## Overview

A migration moves one stack, with its data, from its node (the **old node**) to another node
registered in a Portainer (the **arrival node**). The stack never runs on two nodes at once. It
keeps its identity, repository, rounds and history (decision of 10 Dec).

| Phase | Stack | What happens | Stretch (parent operation) |
| --- | --- | --- | --- |
| A – checks | running | old node `migration.source.check`, arrival `migration.check`, central checks; red blocks, yellow needs an accept tick | none (check children) |
| B – pre-copy | running | arrival networks and volumes created; data filled from a recent copy (or a new hot copy, or a cold backup for a database stack); local images exported and imported; missing images pulled | `migration.precopy` |
| C – switch | stopped from C1 to C5 | C1 stop + restart policy "no" (`RELOCATE` hold); C2 final cold copy; C3 restore of the differences; C3b address probe; C4 create (Portainer or agent); C5 health; C6 catalog switch; C7 reminder | `migration.switch` |
| D – closing | new node | waits for the user; confirm → old Portainer stack, containers, volumes and project networks removed; or "back to the old node" | `migration.cleanup`, `migration.return` |

A failure in C before C6 rolls back by itself: the arrival stack is stopped and removed, and the
old stack gets its policies back and starts again. Volumes filled on the arrival node stay there
(specification).

Between stretches nothing is locked. The stack works normally on its current node, so backups
and rounds run while a migration waits for the switch or the confirmation (proof 7).

## Decisions (settling the three designs)

Each line names the designs it changes: **A** agent, **C** central, **W** web.

- **P1 Protocol range 400–499** for every phase 2 field in `Operation.typed_params` and
  `OperationResult.typed_result` (C kept; A's 320–326 is inside stage 10's declared 300–399
  range, so it is dropped). There are no new `Frame` bodies and no protocol version bump: every
  change is additive.
- **P2 Seven agent types, the agent design's names:** `migration.source.check`,
  `migration.check`, `migration.copy`, `image.export`, `image.import`,
  `network.address_probe` and `stack.remove`. The central's `backup.hot`/`backup.held` become
  `migration.copy` with mode `HOT`/`FINAL`, and the central's "`migration.check` on the old
  node" is `migration.source.check` (C).
- **P3 Capability announcement.** `Hello.operation_types` (field 8) lists the types the agent
  runs. The central stores it on the node (`nodes.agent_operation_types`). A node whose list
  lacks any of the seven types is "agent too old for migration": it is red in `/targets` and in
  check `agent`. An `UNKNOWN_TYPE` rejection still marks the node the same way (A, C, W).
- **P4 The agent reports facts, the central decides levels.** `migration.check` returns typed
  states (port holder, network status, parent status, path status, name status, image
  availability, filesystems), and the central maps them to the check table below. The owner
  policy (red/yellow) lives in Python only (A: its "level per check" becomes facts).
- **P5 Image copies: one restic snapshot per image** (A: required by the
  `--stdin-from-command` carrier) and **one `backup_copies` row per image snapshot**
  (`copy_kind = image`, `image_refs` JSON). The migration keeps the list in
  `stack_migrations.image_copy_ids` (C: was one `image_copy_id`). The export is by
  reference, never by ID, because a save by ID drops the names (A, M4).
- **P6 Image space** = 2 × the old node's image `Size`, the size after a load on the
  containerd store (A, M4) (C: was 1 × the inventory size).
  Only the images to copy count, and nothing that is on the new node already (22 Dec, "Last
  defects of the review").
- **P7 Space margin** = need + 10 % + 1 GiB, the larger of the two proposals (A). Free space
  that cannot be measured is a yellow to accept (A, C, W agree).
- **P8 `stack.remove` has two modes** (A: it was the old node only, with a hold):
  - **with a key:** the stack must be held by the given `RELOCATE` hold and stopped. Its
    containers, the listed volumes (each belonging to the stack and unused outside it) and,
    optionally, its project networks are removed. Containers already gone (a Portainer `DELETE`
    came first) are reported `ALREADY_GONE`; the hold, a journal entry, stays valid until this
    operation prunes it. Used in phase D on the old node, in a rollback on the arrival node
    (agent route, no volumes), and in "Remove what was left" after a return (the arrival stack
    is still held by the return's `stop_new`, P31).
  - **without a key** (leftovers after a cancel or a failed pre-copy): only listed volumes
    labelled `io.ferryway.migration=<migration_id>` with no container, and listed networks with
    no container attached.
  - Never images, bind folders, or anything of another stack.
- **P9 Database stack without any cold copy:** phase B runs one ordinary stage 6 backup (stop,
  copy, guaranteed restart, downtime limit), after a yellow to accept (A Q9 = C Q1). The web
  text `no_cold_copy` ("nothing can be pre-copied") is replaced (W).
- **P10 One check row model:** a row is `{check, outcome, level, params, changed}`, its id is
  `<check>.<outcome>`, and `choices.accepted` lists row ids. The web's separate `images_ack`
  is dropped: the image list is the params of `images.copy`, and its tick is that row's accept
  (W). The web's own yellow ids become outcomes: `images.copy`, `copy_source.database_old`,
  `copy_source.database_none`, `disk.unknown` and `recreate.definition_docker` (W).
- **P11 Ledger levels for the arrival node:** a non-empty bind folder or volume written by
  **this** migration is green ("will be updated"). One written by the attempt it retries
  (`retry_of`) is yellow ("left by the attempt of {date}"). Anything else non-empty stays red,
  as in the specification (A Q12 said yellow for both; C kept).
- **P12 Cancel during the switch** is allowed from C1 to C3b and while C4 waits for Portainer:
  it rolls back (C). The web shows "Cancel" whenever `can.cancel` is true (W).
- **P13 "Back to the old node" brings the data back** (owner decision of 17 Dec, replaces the
  first version, which copied nothing back). `copy_first` (default true, the ticked box of the
  dialog) now means "bring the data written on the new node back to the old one": the new node is
  stopped first, a final cold copy is made there, it is restored on the old node, and only then
  the stack starts there. With the box off the old node starts with the data it had at the switch,
  and what was written since stays only in the volumes left on the new node. Sequence, failures
  and the exit when the new node is lost: "Back to the old node, with its data" below.
- **P14 Switch steps** (one list for the API, the Activity steps and the texts): `recheck`,
  `definition`, `stop`, `final_copy`, `data`, `address_probe`, `recreate`, `health`, `switch`,
  `close`, plus `rollback` on the failure path (A's probe step added to C; W's
  `restore`/`create`/`catalog`/`reminder` renamed to `data`/`recreate`/`switch`/`close`).
- **P15 Downtime limit** (the stack's maximum downtime, decision of 10 Dec) bounds the stop to
  the end of the final copy (C2). The central passes the time left in
  `BackupParams.downtime_limit_s` of the `FINAL` copy. Past it the switch rolls back. The
  detail sends `max_downtime_minutes`, and the summary text says "If the final copy is not done
  {minutes} minutes after the stop, the switch is undone" (W: text adjusted).
- **P16 Child operation types are the real agent types** (`restore.volume.create`,
  `migration.copy`, `stack.stop`, ...), not the web's invented `migration.*` names (W). The
  Activity texts list the types under "Agent contract".
- **P17 No WebSocket event:** the central has no browser event channel today (no WebSocket or
  EventSource client in `web/src`, and the only WebSocket endpoint is the agent channel), so the
  migration pages poll (2 s while something runs, 10 s otherwise), like the restore pages (W).
- **P18 Stopped-at field:** the API calls it `stopped_at`; the database column is
  `first_stop_at` (W, C).
- **P19 Source sizes** come from `migration.source.check` (apparent sizes, measured now), not
  from a copy's manifest (C).
- **P20 Ports are probed without host networking:** the arrival probe reads
  `/host/proc/1/net/{tcp,tcp6,udp,udp6}`, `fib_trie` and `if_inet6` read-only (A, M1). This
  closes the central's open point 3.
- **P21 Portainer:** the same stack name on a second environment of one instance is accepted,
  and `DELETE /api/stacks/{id}?endpointId=` removes the containers and keeps the named volumes,
  on 2.39.9 and 2.45.5 (C spike). This closes the agent's open point 1.
- **P22 Compose adopts a volume carrying `io.ferryway.migration` next to its labels** with no
  warning and keeps the data (A, M5). This closes the central's open point 2.
- **P23 Fixed addresses:** the central sends `network.address_probe` at step `address_probe`
  for every fixed IPv4 address on a macvlan or ipvlan L2 network. An answer fails the step and
  rolls back without any create. IPv6 and ipvlan L3 addresses show as the yellow
  `macvlan.not_probeable` in phase A (A, added to C).
- **P24 Names and paths for `migration.check` come from the central**, read only, under the
  stage 10 path rules (A Q14). The agent answers states only (exists, empty, file, free space,
  holder), never file names inside a path.
- **P25 The new network fields** (`IpamPool.aux_addresses`, `enable_ipv4`) are filled by the
  inventory and by `migration.source.check`. The central sends `enable_ipv4` only to a node that
  announces the phase 2 types (P3).
- **P26 Results and lost results:** every phase 2 result is acknowledged with the existing
  `BackupResultAck` and resent in `Resync` as `JournalEntry.restore_result` (a full
  `OperationResult`) until acknowledged, as stage 10 does. A lost `FINAL` copy result during the
  stop is recovered this way. Until then the parent waits, and the hold keeps the old stack
  down.
- **P27 Phase D keeps** bind folders, external networks, images and the Compose working
  directory, and lists them (A Q7 = C Q7 = W Q16).
- **P28 Restores of the stack are refused while a migration is open** (`migration_open`), also
  in `pending_confirmation` (C).
- **P29 The table is `stack_migrations`**, and the Python package is `ferryway_central/migration/`
  (singular), so that neither clashes with Alembic's `db/migrations` package.
- **P30 Navigation:** one `NAV` entry, `migrations`, in the Work group after Restore (C Q21 = W
  Q4). The shell is not restyled.
- **P31 "Back to the old node" keeps the arrival stack stopped and intact** (W11; C's return
  step `remove_new` is dropped). Its containers may hold data written after the switch in
  their writable layers, so nothing there is deleted without a second, explicit action. The
  stack stays held by the return's `stop_new` (`RELOCATE`, policy "no"), and its key becomes a
  `remnant` claim with `migration_id`. "Remove what was left on {to}" (typed name, step-up) runs
  a cleanup stretch on the arrival node: Portainer `DELETE` when the stack was created there
  through Portainer, then `stack.remove{key, hold: stop_new, volumes, remove_project_networks}`.
  The rollback before C6 still removes the arrival stack, as the specification orders.
- **P32 Check rows: one row per (check, outcome).** Every subject of that outcome (ports,
  networks, images, paths, names) is listed in the row's `params.items`, so the row id
  `<check>.<outcome>` is unique. When a rerun changes the params of a yellow row (for example a
  new image joins `images.copy`), the row is marked `changed` and the central drops its id from
  `choices.accepted`: it must be ticked again. An unchanged row keeps its acceptance.
- **P33 Rebuilt local image (A Q11) is red only.** The agent design's option to confirm copying
  the tag's current build is not offered in the first version: the user redeploys the stack on
  the old node, then checks again.
- **P34 Image operation timeouts:** default 60 min, at most 6 h (A proposed a 30 min default,
  C 60 min; the longer one is used because an export runs while the stack is running).

## State machine

`stack_migrations.state`:

| State | Meaning | Stretch running | Locks | Final |
| --- | --- | --- | --- | --- |
| `checking` | phase A checks running (`POST /migrations` creates the row here) | check children | per child | |
| `ready` | checks done, valid 30 min | – | – | |
| `precopying` | phase B | `migration.precopy` | both nodes exclusive, repository shared | |
| `precopied` | B done, waits for the user's switch | – | – | |
| `switch_checking` | checks again before the switch | check children | per child | |
| `switching` | phase C | `migration.switch` | both nodes exclusive, repository shared | |
| `rolling_back` | C failed before C6, rollback running | `migration.switch` (step `rollback`) | as switching | |
| `rolled_back` | the stack runs on the old node again | – | – | |
| `rollback_failed` | a rollback gate cannot be met; the stack may be down on both nodes | – | – | |
| `pending_confirmation` | C6 done; the old stack is stopped and intact | – | – | |
| `returning` | "back to the old node" | `migration.return` | both nodes exclusive, repository shared | |
| `cleaning` | phase D, after `confirmed_at` | `migration.cleanup` | old node exclusive | |
| `closed` | cleanup done, or closed without cleaning up | – | – | yes |
| `returned` | back on the old node | – | – | yes |
| `cancelled` | cancelled before C6, or expired | – | – | yes |
| `failed` | a pre-copy step failed, a node was revoked or deleted, or the stack was deleted, before C6 | – | – | yes |

Transitions:

```text
checking -> ready -> precopying -> precopied -> switch_checking -> precopied
precopied -> switching -> pending_confirmation -> cleaning -> closed
switching -> rolling_back -> rolled_back -> (switch_checking | precopying | cancelled)
rolling_back -> rollback_failed -> rolled_back      (start on the old node, healthy; "retry the arrival stop" first when needed)
switching (C1 stop closed by an admin, Portainer deploy unknown) -> rollback_failed
pending_confirmation -> returning -> returned
returning -> pending_confirmation                   (way back: the stack runs on the new node again, or `start_new` is offered)
rollback_failed -> rolled_back                      (also with the new node lost: `start-origin` with `arrival_lost`)
pending_confirmation -> closed                      (close without cleaning up: old node lost)
switching (C0 red, C1 failed) -> precopied
precopying -> failed;  any non-final state before C6 -> cancelled (cancel, expiry)
ready | precopied | rolled_back -> precopying       (pre-copy again)
```

"Retry" from a final state creates a new row with the same target and choices, and with
`retry_of` (P11). The checks know the volumes and folders of every earlier attempt, through the
whole chain of `retry_of`, and show them as `earlier_attempt`; the accepted pre-copy takes
exactly those into the new row's ledger as filled ("What the migration finds of its own").

Steps of each stretch (`operation_steps`, shown on the page and in Activity):

| Stretch | Steps |
| --- | --- |
| `migration.precopy` | `recheck`, `prepare`, `source`, `data`, `images`, `close` |
| `migration.switch` | `recheck`, `definition`, `stop`, `final_copy`, `data`, `address_probe`, `recreate`, `health`, `switch`, `close`, `rollback` |
| `migration.return` | `recheck`, `stop_new`, `copy`, `data`, `switch_back`, `start_old`, `close`, `rollback` |
| `migration.cleanup` | `recheck`, `portainer`, `remove`, `close` |

The failure tables of the central design (phase C, return, cleanup) apply, without the return's
step 6 row (P31), and with one row added for `address_probe`: an answer, `NETWORK_MISSING` or a failure → the rollback of
central point 22 without the arrival stop (nothing was created as a stack there), state
`rolled_back`, reason `address_in_use` or `address_probe_failed`.

The `can` flags (computed by the central, never by the web): `cancel`, `precopy`, `switch`,
`confirm`, `return`, `return_lost`, `start_new`, `start_origin`, `start_origin_lost`,
`arrival_stop`, `remove_prepared`, `close`, `retry`, `retry_cleanup`, `portainer_retry`, `check`,
`edit_choices`. Each is false for observers, and false while the central is held after a
recovery, except `start_origin` (central point 34). `start_origin`, `start_new` and
`arrival_stop` are false while one of them has no outcome yet. `start_origin` is true in
`rollback_failed`, and also in `rolled_back` and `returned` while `origin_healthy` is false (the
stack is on the old node but its start did not end well); `switch` and `precopy` are false in
that case.

## Checks (phase A and `switch_checking`)

One row per (check, outcome): `{check, outcome, level, params, changed}`, id
`<check>.<outcome>`, every subject in `params.items` (P32). `params` holds names, paths, ports,
sizes, interface names and dates only. Red blocks; yellow must be
listed in `choices.accepted`; green informs. Text key: `migration.checks.<check>.<outcome>`.

| Check | Outcome | Level | Source |
| --- | --- | --- | --- |
| `role` | `not_admin` | red | session |
| `recovery_hold` | `held` | red | settings |
| `nodes` | `unreachable`, `revoked`, `same_node`, `portainer_down` | red | nodes, Portainer |
| `agent` | `too_old` | red | `Hello.operation_types`, `UNKNOWN_TYPE` |
| `stack_busy` | `migration_open`, `restore_open`, `backup_unknown`, `destination_change` | red | catalog |
| `stack_busy` | `backup_waiting` | yellow | catalog |
| `stack_running` | `not_running` | yellow | inventory (the stack is created and started on arrival) |
| `repository` | `missing`, `password_mismatch`, `unreachable`, `none` | red | catalog |
| `repository` | `check_failed` | yellow | catalog |
| `copy_source` | `recent` (date), `hot` (a hot copy will be made: no fresh copy, or it lacks an item) | green | copies |
| `copy_source` | `database_old` (date), `database_none` (a cold backup with stop runs in B, P9), `items_not_in_copy` (database stacks only) | yellow | copies, `has_database` |
| `items` | `nothing` | red | inventory |
| `items` | `excluded_copied` | green | inventory (items excluded from backups are copied anyway) |
| `ports` | `taken` (holder `LISTENER`, `CONTAINER_RUNNING`, `CONTAINER_RESTARTS`), `address_missing` | red | `migration.check` |
| `ports` | `stopped_container`, `not_available`, `undeclared` (host-network containers) | yellow | `migration.check`, `migration.source.check` |
| `ports` | `free` | green | |
| `networks` | `conflict` (setting names), `subnet_overlap` | red | `migration.check` |
| `networks` | `labels_differ`, `new_subnet`, `other_subnet` (see below) | yellow | both checks |
| `networks` | `create`, `same` | green | |
| `macvlan` | `parent_missing` (candidates; no choice made), `no_candidate`, `parent_busy` | red | `migration.check` |
| `macvlan` | `parent_shared_idle`, `not_probeable` (IPv6, ipvlan L3) | yellow | |
| `macvlan` | `same`, `chosen`, `vlan_created`, `addresses_kept` | green | |
| `images` | `unavailable`, `changed_locally`, `tag_in_use` | red | both checks |
| `images` | `copy` (list, sizes), `tag_moved` (copied, not pulled), `tag_exists` (accepting moves the tag) | yellow | |
| `images` | `pullable`, `present` (also: the tag names the old node's image, or the copy this migration loaded) | green | |
| `architecture` | `different` | red | both platforms |
| `disk` | `short` (free, need, margin) | red | `migration.check` filesystems |
| `disk` | `unknown` | yellow | |
| `disk` | `enough` | green | |
| `names` | `taken` (stack, container, non-empty volume, volume with other settings, claim of another stack, Portainer stack of that name on the arrival environment) | red | `migration.check`, claims, Portainer |
| `names` | `earlier_attempt` | yellow | label or ledger of an earlier attempt (`retry_of` chain) |
| `names` | `own` (label, or a volume in this ledger as filled), `reusable` (empty volume) | green | |
| `binds` | `not_empty`, `file_bind`, `unsupported` | red | `migration.check` |
| `binds` | `earlier_attempt`, `system_missing` | yellow | |
| `binds` | `create`, `own` | green | |
| `recreate` | `unsafe_setting`, `stack_exists` | red | `restore.stack.check` (agent route) |
| `recreate` | `agent_route` (reason), `definition_docker`, `definition_drift` | yellow | definition |

**Subnets Docker chose** (24 Dec, `migration/specs.py`). Every Engine starts from the same pools, so
the subnet of a network made without one is often taken on the other node. Inspected, it cannot be
told from one the user wrote: it counts as Docker's when it has the size and the place of the
default pools, no range, a bridge network, and no container of the stack has a fixed address in
it. An external network is still asked for with its own subnet. When that is taken it is made without one, `new_subnet`;
when the network exists there and only the subnet differs it is used, `other_subnet`. Both must be
accepted, since something outside the stack may name the subnet. Any other subnet stays red.

Check results are valid for 30 minutes. `PATCH` reruns the affected checks. A generation
counter discards late results (stage 10).

Row `params` the web texts read (web track, added at the build; the central fills them, any key
may be missing and then shows empty):

| Key | Rows | Value |
| --- | --- | --- |
| `items` | every row with subjects | list of strings, or objects: `{port, protocol}` (ports), `{name}`, `{reference}`, `{path}`, `{network}`; shown joined by ", " |
| `items` of `macvlan.parent_missing` | the picker | `{network, parent, candidates: [iface]}` per network |
| `items` of `images.copy` | the image list | `{reference, size (bytes), services: [name]}` per image |
| `items` of `copy_source.items_not_in_copy` | what is first copied inside the stop | `{name, size (bytes)}`; a new size alone keeps the acceptance |
| `date` | `copy_source.recent`, `copy_source.database_old`, `names.earlier_attempt`, `binds.earlier_attempt` | ISO 8601 time |
| `free`, `need`, `margin` | `disk.short`, `disk.enough` | bytes |
| `from_arch`, `to_arch` | `architecture.different` | `amd64`, `arm64`, ... |
| `reason` | `recreate.agent_route` | the stage 10 route reason code |

`PATCH /migrations/{id}` sends only the key that changed: `{choices: {accepted: [...]}}` (the
whole list) or `{choices: {macvlan_parents: {...}}}` (the whole map). The answers of `check`,
`portainer-retry`, `confirm`, `retry-cleanup`, `start-origin` and `remove-prepared` are not
read: the web reads `GET /migrations/{id}` after each.

## Agent contract

### Types

| Type | Field | Node | Grant | Slot | Timeout default / max |
| --- | --- | --- | --- | --- | --- |
| `migration.source.check` | 400 | old | – | long | 30 min / 2 h |
| `migration.check` | 401 | arrival | – | long | 10 min / 30 min |
| `migration.copy` | 402 | old (stack's node) | write | long | `HOT` 24 h; `FINAL` the time left of the downtime limit (P15) |
| `image.export` | 403 | old | write | long | 60 min / 6 h |
| `image.import` | 404 | arrival | read | long | 60 min / 6 h |
| `network.address_probe` | 405 | arrival | – | long | 2 min |
| `stack.remove` | 406 | old or arrival | – | long | 30 min (the agent's own bound for a removal once it began) |

The checks take the long slot too, because they run probe containers. The central runs the two
nodes' checks in parallel, and the checks of one node in sequence.

Reused unchanged: `inventory`, `definition.read`, `restore.volume.create`,
`restore.network.create` (+ P25 fields), `restore.data`, `restore.images.check`,
`restore.stack.check`, `restore.stack.recreate`, `stack.stop`, `stack.start`.

Every phase 2 type is journaled like the stage 10 types. Its result is resent in `Resync`
(`JournalEntry.restore_result`, `type` set) until the central's `BackupResultAck`. The entry stays for
days after that: the network labels and options of `migration.source.check`, which may hold a
credential, leave it with the acknowledgement (24 Dec, end-to-end leak sweep). Progress uses
the existing `Progress` frame. `migration.copy` also sends `BackupStepEvent` frames with the
steps `prepare` and `copy`. Parameters that break a rule are rejected at acceptance
(`REJECT_REASON_INVALID`): unknown names, a path outside the stage 10 rules, more than 64
addresses, a `FINAL` copy without a hold id.

### Protocol changes (`proto/ferryway/agent/v1/channel.proto`)

Additive fields on existing messages:

| Message | Field | Number |
| --- | --- | --- |
| `Hello` | `repeated string operation_types` | 8 |
| `IpamPool` | `map<string,string> aux_addresses` | 4 |
| `RestoreNetworkCreateParams` | `optional bool enable_ipv4` | 10 |

`Operation.typed_params` / `OperationResult.typed_result`:

| Field | Params | Result |
| --- | --- | --- |
| 400 `migration_source_check` | `MigrationSourceCheckParams{stack_key, stack_id, volumes, binds, timeout_s}` | `MigrationSourceCheckResult{failure, items[MigrationItemSize], networks[MigrationNetwork{spec: RestoreNetworkCreateParams, external, containers}], fixed_addresses, images[MigrationImageFact], platform, host_network_containers}` |
| 401 `migration_check` | `MigrationCheckParams{project_key, container_names, volumes[RestoreVolumeCreateParams], bind_paths, ports[PublishedPort], networks[MigrationNetworkCheck{spec, parent_override, fixed_ipv4, fixed_ipv6}], image_refs, space[MigrationSpaceItem{kind, name, bytes}], own_migration_ids, own_paths, timeout_s}` | `MigrationCheckResult{failure, platform, ports[MigrationPortState], networks[MigrationNetworkState], interfaces, images[MigrationImageState], names[MigrationNameState], paths[MigrationPathState], filesystems[MigrationFilesystem], host_view}` |
| 402 `migration_copy` | `MigrationCopyParams{backup: BackupParams, mode HOT/FINAL, hold_operation_id, migration_id}` | `MigrationCopyResult{failure, copy: BackupResult}` |
| 403 `image_export` | `ImageExportParams{stack_key, stack_id, repository, references, platform, timeout_s}` | `ImageExportResult{failure, images[ImageExported{reference, image_id, tar_bytes, sha256, snapshot_id, data_added, failure}]}` |
| 404 `image_import` | `ImageImportParams{repository, images[ImageImportItem{snapshot_id, source_image_id, references, tar_bytes, sha256, replace_tag}], platform, timeout_s}` | `ImageImportResult{failure, images[ImageImported{snapshot_id, references, image_id, loaded, failure}]}` |
| 405 `network_address_probe` | `NetworkAddressProbeParams{network, ipv4, timeout_s}` | `NetworkAddressProbeResult{failure, answers[AddressProbeAnswer{ipv4, answered, mac}]}` |
| 406 `stack_remove` | `StackRemoveParams{stack_key, stack_id, hold_operation_id, volumes, networks, remove_project_networks, migration_id, timeout_s}` | `StackRemoveResult{failure, objects[RemovedObject{kind, name, state, reason}], hold_released}` |

New enums: `MigrationFailure` (shared failure of the seven types), `MigrationPortHolder`,
`MigrationNetworkStatus`, `MigrationParentStatus`, `MigrationImageAvailability`,
`MigrationPathStatus`, `MigrationNameStatus`, `MigrationCopyMode`, `RemovedState`. The proto
file's comments are the field-level reference. `RestoreRepository` is reused for the image
operations: the grant of the operation decides read or write access.

### Rules the agent enforces (from the agent design)

- **`migration.source.check`:** every volume and bind must belong to the stack (the
  `BackupParams` rule). Sizes are apparent sizes from the probe. Networks come as read at API
  1.48. `matches_containers` is false when the reference's `Id` differs from a container's
  `.Image` (agent point 15).
- **`migration.check`:** stage 10 probe container (host `/` read-only at `/host`, no network,
  `DAC_READ_SEARCH`, `no-new-privileges`). Ports come from `/host/proc/1/net` and
  `PortBindings`. An unreadable source is `NOT_AVAILABLE`, never free. Pullability comes from
  `GET /distribution/{ref}/json` (200 / 401, 403, 404 / 500, timeout). Free space comes from
  `statfs` on the nearest existing parent, grouped by `st_dev`, with `/var/lib/containerd`
  counted too when it exists. A volume carrying `io.ferryway.migration=<own id>` is
  `VOLUME_OWN`; a path in `own_paths` is `OWN`.
- **`migration.copy`:**
  - `HOT` is refused on a held stack. Its data tags are the stage 6 tags plus
    `fw-copy=precopy,fw-migration=<id>`.
  - `FINAL` needs `hold_operation_id` to be the active `RELOCATE` hold, and no container of the
    key running. Both are checked before restic and again after it, on a new scan. A container
    found running after the copy, started meanwhile, recreated, added or removed gives
    `STARTED_DURING_COPY`.
  - Neither mode ever stops or starts a container. The central never sends `HOT` for a stack
    with `has_database`.
- **`image.export`:** only `Config.Image` references of the stack's containers whose `Id`
  still matches (`IMAGE_CHANGED_LOCALLY` otherwise), and never one by digest (`BY_DIGEST`). The
  agent streams
  `GET /images/{ref}/get?platform=` and frames the tar into the helper's stdin. Inside the
  helper, a FIFO feeds `restic backup --stdin-from-command -- ferryway-agent image-relay`. The
  snapshot file is `/images/<id hex>.tar` with tags `fw-stack`, `fw-op`, `fw-kind=image`. A
  cut stream leaves no snapshot.
- **`image.import`:**
  - **Pass 1** reads the tar headers: every name the tar applies must be among `references`
    (`UNEXPECTED_TAG`), and the byte count and sha256 must match.
  - A reference that names another image on the node is `TAG_EXISTS` unless `replace_tag`. It
    is always `TAG_IN_USE` when a container uses it.
  - Repeat (a phase B resume, a retry): the central sets `replace_tag` for references its ledger
    records as imported by this migration or the one it retries, so a repeat never stops on its
    own earlier load. Image IDs are never compared (they differ across stores, M4). Whether the
    agent can recognise "same image" by itself (the tar's config digest against the present
    image) is open point 10.
  - **Pass 2** streams the tar into `POST /images/load?quiet=1&platform=` and parses every
    response line: an `errorDetail` fails with `LOAD`, even after HTTP 200.
- **`network.address_probe`:** a service container with `NET_RAW` only joins the network, takes
  one address from its IPAM range, and runs duplicate address detection for each address.
- **`stack.remove`:** P8. The list of objects is journaled before the first removal. A repeat
  reports `ALREADY_GONE`. The hold is pruned at the end (`hold_released`).

### Service containers added

| Action | Mounts | Network | Capabilities | Secrets |
| --- | --- | --- | --- | --- |
| migration probe (both checks) | host `/` read-only at `/host`; volumes read-only | none | `DAC_READ_SEARCH` | none |
| migration copy | as the stage 6 backup container | agent's | as stage 6 | repository |
| image export, image import | none | agent's | none | repository (stdin) |
| address probe | none | the probed network | `NET_RAW` | none |

## Central sequence (phases B–D, the child each step sends)

- **B `prepare`:**
  - `restore.network.create` for each external network that is missing, with the parent from
    `choices.macvlan_parents` applied (the VLAN suffix is kept);
  - `restore.volume.create` for each volume, with its Compose labels plus
    `io.ferryway.migration=<id>`.
- **B `source`:** the newest live data copy, when it is newer than 24 h, or for a database stack
  whatever its age; otherwise `migration.copy{HOT}`; for a database stack with no copy, a stage
  6 `backup` (`copy_kind = migration`).
- **B `data`:** `restore.data{stack_key: "", items, overwrite_nonempty per ledger item}`.
- **B `images`:** `image.export` (old), then `image.import` (arrival), then
  `restore.images.check{pull: true}` (arrival).
- **C `recheck`, `definition`:** locks; fresh inventories; the checks that can change;
  `definition.read` on the old node. The parent of C2 is fixed here (central point 38).
- **C `stop`:** `stack.stop{RELOCATE, set_restart_policy_no: true}` (old).
- **C `final_copy`:** `migration.copy{FINAL, hold, parent: the last copy made with the stack stopped}` (old), then
  a wait for the copy to be `ok` (agent route only, 10 min).
- **C `data`:** `restore.data` (arrival) with the final snapshot.
- **C `address_probe`:** `network.address_probe` (arrival), only when there are fixed IPv4
  addresses.
- **C `recreate`:** Portainer `POST /api/stacks/create/standalone/string`, or
  `restore.stack.recreate` (arrival).
- **C `health`:** `stack.start{CHECK}` (arrival) on the Portainer route; on the agent route it
  is part of the recreate.
- **C `switch`:** the stage 10 identity transaction with reason `migration`.
- **Rollback:**
  1. `stack.stop{RELOCATE}` on the arrival node (the gate);
  2. on the Portainer route Portainer `DELETE`, then (both routes) `stack.remove{key, hold}`
     without volumes, which also prunes the arrival stop's hold (integration fix);
  3. `stack.start{HELD, restore_restart_policy}` on the old node.
- **Return** (details in "Back to the old node, with its data"):
  1. `stack.stop{RELOCATE, set_restart_policy_no: true}` (new node);
  2. `migration.copy{FINAL, hold: that stop}` (new node), with `copy_first`;
  3. `restore.data{stack_key: the old node's key, overwrite_nonempty: true}` (old node), with
     `copy_first`;
  4. the identity switch back;
  5. `stack.start{HELD, hold: C1's stop, restore policies}` (old node);
  6. nothing removed on the new node (P31); "Remove what was left" does it later.
- **D:** Portainer `DELETE` of the old stack, then `stack.remove{key, hold: C1's stop, volumes,
  remove_project_networks: true}` (old).

Every start on the other node waits for the stage 10 gate: an arrival stop that succeeded (or
answered `STACK_UNKNOWN`), and no arrival child in `sent`, `running` or `unknown`. The arrival stops
of a rollback have `keep_stopped` (24 Dec): one that fails starts nothing there again. Without it the
agent started the stack again, and when that node was then lost the old node could be started too.

## REST API (`/api/v1`)

Errors follow stage 2: `{detail, code, params}`, with codes below. Step-up uses the existing
`X-Ferryway-Totp` header and is spent only in the transaction that accepts the request. A typed
name is the body field `name`, compared with the stack name (`name_mismatch`).

| Method and path | Role | Body | Answer | State gate / errors |
| --- | --- | --- | --- | --- |
| `GET /migrations?stack_id=&open=&cursor=&limit=` | all | – | `{items: MigrationSummary[], next_cursor}` newest first (the `GET /operations` paging) | – |
| `GET /migrations/targets?stack_id=` | admin | – | `{migratable: {ok, reason}, targets: [{node_id, name, connected, portainer: {instance_id, environment_name} \| null, architecture, agent_version, eligible, reason, route}]}` | `route`: `portainer_move`, `portainer`, `agent`; reasons `not_connected`, `portainer_down`, `revoked`, `agent_too_old`, `architecture`; `migratable.reason` `portainer_down`, `no_definition`, `missing`, `migration_open` |
| `POST /migrations` | admin | `{stack_id, target_node_id}` | 201 `{migration_id}`; state `checking` | `migration_open`, `stack_not_migratable`, `target_not_eligible`, `recovery_hold` |
| `GET /migrations/{id}` | all | – | `MigrationDetail` | 404 `not_found` |
| `PATCH /migrations/{id}` | admin | `{choices: {accepted?: string[], macvlan_parents?: {network: iface}}}` | `MigrationDetail` | `ready`, `precopied`, `rolled_back`; `wrong_state` |
| `POST /migrations/{id}/check` | admin | – | 202 | `ready`, `precopied`, `rolled_back`; `wrong_state`, `node_busy` |
| `POST /migrations/{id}/precopy` | admin | – | 202 `{operation_id}` | `ready`, `precopied`, `rolled_back`; `checks_failed`, `checks_stale`, `warnings_not_accepted`, `macvlan_choice_missing`, `node_busy`, `round_running`, `destination_change_running`, `recovery_hold` |
| `POST /migrations/{id}/switch` | admin, step-up | `{name}` | 202 `{operation_id}` | `precopied`, `rolled_back`; 409 `checks_failed` (body carries the new `checks`), `checks_stale`, `warnings_not_accepted`, `name_mismatch`, `node_busy`, `recovery_hold` |
| `POST /migrations/{id}/cancel` | admin | – | `MigrationDetail` | `can.cancel`; `wrong_state` |
| `POST /migrations/{id}/portainer-retry` | admin | – | 202 | while C4 or the cleanup waits for Portainer |
| `POST /migrations/{id}/return` | admin, step-up | `{name, copy_first: bool = true, arrival_lost: bool = false}` | 202 `{operation_id}` | `pending_confirmation`; `arrival_unreachable`, `origin_unreachable`, `origin_gone`, `recovery_hold`, `origin_data_partial` (`copy_first` false while the old data are partly overwritten), `arrival_not_lost` (`arrival_lost` without `can.return_lost`), `origin_key_taken` |
| `POST /migrations/{id}/start-new` | admin, step-up | `{name}` | 202 `{operation_id}` | `can.start_new`; `arrival_unreachable`, `origin_unreachable`, `old_stack_running`, `outcome_unknown`, `recovery_hold` |
| `POST /migrations/{id}/confirm` | admin, step-up | `{name}` | 202 | `pending_confirmation`; `arrival_not_running`, `remnant_running`, `outcome_unknown`, `recovery_hold` |
| `POST /migrations/{id}/close` | admin, step-up | `{name}` | `MigrationDetail` | `pending_confirmation`, `cleaning`, `rollback_failed`; old node revoked, deleted or unreachable for over 1 day; `wrong_state` |
| `POST /migrations/{id}/retry-cleanup` | admin | – | 202 | after a failed cleanup stretch |
| `POST /migrations/{id}/start-origin` | admin, step-up | `{name, arrival_lost: bool = false}` | 202 | `can.start_origin`, or `can.start_origin_lost` with `arrival_lost`; `arrival_not_lost`, `arrival_unreachable`, `arrival_running`, `arrival_restart_policy`, `portainer_deploying`, `outcome_unknown` |
| `POST /migrations/{id}/arrival-stop` | admin | – | 202 | `rollback_failed` (not while held after a recovery); `arrival_unreachable`, `recovery_hold` |
| `POST /migrations/{id}/remove-prepared` | admin (+ step-up after a return) | `{name}` | 202 | final states and `rolled_back` with ledger objects on the arrival node; `arrival_unreachable`, `wrong_state`, `portainer_other_instance`. The migration's Portainer stack there is deleted first, by the accepted operation, which ends failed (`portainer_unavailable`, `portainer_ambiguous`) with nothing removed when Portainer does not do it |
| `POST /migrations/{id}/retry` | admin | – | 201 `{migration_id}` | final states |
| `POST /migrations/{id}/children/{operation_id}/close` | admin, step-up | `{name}` | `MigrationDetail` | an `unknown` child |

`MigrationSummary`: `id, stack_id, stack_name, from_node_id, from_node_name, to_node_id,
to_node_name, state, created_at, updated_at, switched_at, waiting_days, failure_reason`.

`MigrationDetail` = summary plus:

```text
checks: [{check, outcome, level, params, changed}], checks_pending: bool, checked_at
choices: {accepted: [row id], macvlan_parents: {network: iface}}
precopy: {copy_id, copy_time, hot: bool, finished_at, duration_ms} | null
final_full_check: null | "option" | "first_copy" | "hidden_change" | "check_failed" | "not_compared"  (why the copy with the stack stopped reads every file; central design, point 38)
operation_id (current stretch) | null, steps: [{name, state, started_at, finished_at, message}]
children: [{id, type, state, node_id, step, progress: {percent, bytes_done, total_bytes} | null, failure_reason}]
stopped_at, downtime_ms, max_downtime_minutes | null
failure_step, failure_reason
route: portainer | agent_compose | agent_description, route_reason
addresses: {old_address | null, new_address | null, ports: [{port, protocol}], macvlan: [{network, ip}]}
left: {node_id, node_name, containers: [], volumes: [{name, size}], binds: [], kept: [{kind, name, reason}]} | null
prepared: {containers: [], volumes: [], networks: [], images: [], binds: [], portainer_stack: bool} | null   # arrival node
can: {cancel, precopy, switch, confirm, return, return_lost, start_new, start_origin,
      start_origin_lost, arrival_stop, remove_prepared, close, retry, retry_cleanup,
      portainer_retry, check, edit_choices}
origin_healthy: bool | null      # the last start on the old node (rollback, return, start-origin)
arrival_healthy: bool | null     # the last start on the new node (switch, way back, start-new)
origin_data: null | "partial" | "returned"   # see "Back to the old node, with its data"
return_copy: {copy_id, copy_time} | null     # the final copy of the new node made by a return
confirmed_by | null, confirmed_at | null, retry_of | null, expires_at | null
```

Additions to existing endpoints (central track):

- `GET /stacks/{id}` gains `migration: {id, state} | null` (the open one);
- `GET /stacks/{id}/claims` rows gain `migration_id`;
- `GET /operations` and `GET /operations/{id}` rows gain `migration_id`;
- `GET /overview` gains `migrations: {pending: [], running: [], attention: []}`, each
  `{id, stack_id, stack_name, from_node_name, to_node_name, state, since, waiting_days, percent}`;
- the alerts `migration_waiting`, `migration_rolled_back` and `stack_not_restarted` (variant
  `migration`) link to `/migrations/{id}`;
- `POST /restores`, restore `start`, `PUT /stacks/{id}/destination` and the move answer 409
  `migration_open`, and "back up now" answers 409 `migration_in_progress` while a stretch runs.

Error codes (web `CODE_KEYS`, context `migration`): `migration_open`, `migration_in_progress`,
`stack_not_migratable`, `target_not_eligible`, `checks_failed`, `checks_stale`,
`warnings_not_accepted`, `macvlan_choice_missing`, `node_busy`, `round_running`,
`destination_change_running`, `recovery_hold`, `arrival_running`, `arrival_unreachable`,
`arrival_not_running`, `origin_unreachable`, `origin_gone`, `remnant_running`, `wrong_state`,
`name_mismatch`, `outcome_unknown`, `origin_data_partial`, `arrival_not_lost`,
`origin_key_taken`, `old_stack_running`, `items_changed`.

Failure reasons (`failure_reason`, text `migration.failures.<code>`): `central_restarted`,
`recovery_hold`, `checks_failed`, `checks_stale`, `definition_changed`, `origin_stop_failed`,
`final_copy_failed`, `final_copy_meta`, `downtime_limit`, `cancelled`, `data_failed`,
`address_in_use`, `address_probe_failed`, `recreate_failed`, `portainer_unavailable`,
`not_healthy`, `rollback_blocked`, `origin_not_healthy`, `precopy_failed`, `arrival_changed`,
`image_failed`, `node_revoked`, `stack_deleted`, `remnant_running`, `queue_expired`,
`expired`; from the review fixes `items_changed` (volumes or folders of the stack changed after
the pre-copy: pre-copy again), `old_stack_running` (the stack was started on the old node during
the switch), `origin_unreachable` (the old node did not answer just before the creation),
`return_stop_failed`, `return_stop_unknown`, `return_copy_failed`, `return_data_failed`,
`origin_start_failed` (the return's way back), `arrival_not_healthy`, `remove_failed` (cleanup).

## Data model – Alembic revision `stack_migrations`

File `*_stack_migrations.py` in `central/src/ferryway_central/db/migrations/versions/` (its number
moves when `main` gets a revision; phase 2's come after), made with `./dev py-migration`, tested up and down on
SQLite and PostgreSQL. Models in `db/models_migration.py`.

- **`stack_migrations`** (new):
  - **plan:** `id` uuid7, `state` String(24), `stack_id` FK, `origin_node_id` FK,
    `target_node_id` FK, `created_by` String(64), `created_at`, `updated_at`, `expires_at`,
    `items` JSON, `choices` JSON, `recreate_route` String(32), `route_reason` String(64),
    `expected_key` String(512), `preflight` JSON (safe), `preflight_at`, `generation` Integer,
    `retry_of` FK self nullable;
  - **run:** `source_copy_id`, `hot_copy_id`, `final_copy_id` (FK `backup_copies`, nullable);
    `image_copy_ids` JSON; `precopy_operation_id`, `switch_operation_id`,
    `return_operation_id`, `cleanup_operation_id`, `stop_operation_id` (C1 hold),
    `arrival_stop_id` (FK `operations`, nullable); `step` String(32), `phase` String(32),
    `phase_until`; `origin_action` String(16); `origin_was_running` Boolean;
    `previous_policies` JSON; `stopped_containers` JSON; `origin_portainer_stack_id` Integer,
    `origin_portainer_instance_id` FK; `portainer_stack_id_created` Integer,
    `portainer_create_sent_at`; `recreated_key` String(512); `first_stop_at`,
    `switched_at`; `downtime_ms` BigInteger; `confirmed_at`, `confirmed_by` String(64),
    `closed_at`; `failure_step` String(32), `failure_reason` String(64); `arrival_objects`
    JSON (ledger: kind, name, created, filled, at; `portainer_stack` also instance); `removed` JSON; `result` JSON (safe);
  - partial unique index `uq_stack_migrations_open` on `stack_id` where `state` not in
    (`closed`, `returned`, `cancelled`, `failed`); index on `state`.
- **`operations`:** `migration_id` (FK `stack_migrations`, nullable, indexed).
- **`backup_copies`:** `migration_id` (nullable), `hot` Boolean default false, `image_refs`
  JSON (image copies only). Check constraint: `hot` only with `copy_kind = 'migration'`.
- **`stack_key_claims`:** `migration_id` (nullable); `closed_reason` gains `removed`.
- **`nodes`:** `agent_operation_types` JSON (from `Hello`, P3).
- **`stack_node_history.reason`:** values `migration`, `migration_return` (String(16), no
  schema change).
- `network_specs` (sealed, like the definitions): the exact settings of the stack's networks,
  labels and driver options included. Read only to build the frames `migration.check` and
  `restore.network.create`; emptied when the migration is final.
- Never stored: definition text, environment values, passwords, file names inside a path.
- Catalog copy (stage 11): the table and new columns are exported. A copy is requested at the
  reserved claim, at C6, at the return's switch back, at confirmation and at the end of the
  removal.

## Build tracks and file ownership

The contract is frozen at the commit of this document: `channel.proto` and both generated
files. A later change must be additive. It is made by the **agent track only**, with
`./dev proto` and a note in this document, and announced to the central track. The central
track never edits `channel.proto`.

### Track 1 – agent (Go)

Owns:

- `agent/internal/migration/` (new package): `executor.go` (the seven types), `sourcecheck.go`,
  `check.go`, `hostview.go` (`/host/proc/1/net`, `fib_trie`, `if_inet6`, `/sys/class/net`),
  `ports.go`, `netcheck.go`, `space.go`, `images.go` (export, import, two passes),
  `relay.go` (`image-relay` framing), `probe.go` (address probe), `remove.go`, `copy.go` (the
  `migration.copy` wrapper over the backup executor), with their tests;
- `agent/internal/backup/` changes needed by `migration.copy` (a no-stop/no-start copy entry
  point; hot tags);
- `agent/internal/restore/` changes: `networks.go` (`aux_addresses`, `enable_ipv4`, in
  `existed`/`conflict`), the journal reuse for the phase 2 types;
- `agent/internal/inventory/` (fill `IpamPool.aux_addresses`);
- `agent/internal/ops/ops.go` (routing of the seven types, parameter validation) and
  `agent/internal/channel/channel.go` (`Hello.operation_types`);
- `agent/cmd/ferryway-agent/main.go` (`image-relay` subcommand);
- `proto/` and `agent/internal/protocol/gen/` + `central/.../protocol/gen/` (regeneration
  only, P-rule above);
- Go integration tests against dind 28.0.4 and 29.10.0 (`./dev go-it`), prefix `p2-agent`.

### Track 2 – central (Python)

Owns:

- `central/src/ferryway_central/migration/` (new package): `model.py` (states, steps, row
  helpers), `checks.py` (fact → row mapping, the check table), `plan.py`, `service.py`
  (stretches, sweeps, central restart), `children.py` (child dispatch, results, Resync),
  `rollback.py`, `alerting.py`;
- `central/src/ferryway_central/db/models_migration.py`, the `models.py` additions
  (`nodes.agent_operation_types`), `db/models_operations.py` (`migration_id`, `hot`,
  `image_refs`), `db/models_restore.py` (claims `migration_id`), and
  `db/migrations/versions/*_stack_migrations.py`;
- `central/src/ferryway_central/api/migrations.py` (new) and its router registration, plus the
  additions to `api/stacks.py`, `api/restores.py` (claims, `migration_open`),
  `api/operations.py`, `api/overview.py`/`overview.py`, `api/backups.py`
  (`migration_in_progress`), `api/destinations.py`;
- `channel/handler.py` (store `Hello.operation_types`), `operations/dispatcher.py`,
  `portainer/client.py` (`delete_stack`, `get_endpoint`), `schedule/model.py`
  (`LONG_STACK_TYPES`: the four `migration.*` parents), `maintenance/plan.py` and
  `retention/policy.py` (`hot`, `migration_pending`, image copy rule),
  `restores/` (refusal `migration_open`, the claim filter), `recovery/` (hold rules);
- `notify/catalog.json`, `notify/events.py`, `notify/migration_hooks.py` (new: alert
  `migration_rolled_back`, `migration_waiting` sweep);
- `central/tests/` (new `test_migration_*.py`, `migration_fixtures.py`) and `tests/e2e/`:
  `migration.py` (new, proofs M1–M8) and the `run.py` entry for `./dev e2e`, prefix
  `p2-central`.

The central track starts against fakes of the agent results: protobuf messages built in
`central/tests/migration_fixtures.py`. The end-to-end proofs wait for the agent track.

### Track 3 – web (Vue)

Owns:

- `web/src/lib/migrations.ts`; `web/src/views/MigrationsView.vue`,
  `MigrationTargetView.vue`, `MigrationView.vue`; `web/src/components/migration/*`;
- `web/src/components/restore/CheckList.vue` (generalised, restore behaviour kept) and
  `StackRestores.vue` (filter of claims with `migration_id`);
- additions only: `web/src/router/index.ts` (three routes), `web/src/lib/navigation.ts` (one
  `NAV` entry), `web/src/lib/activity.ts` (types and steps), `web/src/lib/errors.ts`
  (`CODE_KEYS`, `ErrorContext` `migration`), `web/src/views/StackDetailView.vue` (header button
  and banner), `web/src/views/OverviewView.vue` (card), `ActivityView.vue` and
  `OperationView.vue` (link "Open the migration");
- `web/src/i18n/locales/en.ts` and `it.ts` (namespace `migration`, `nav.migration`,
  `overview.migrations.*`, `activity.types.*`, `errors.migration*`);
- `web/src/__tests__/migration*.ts` and the e2e-ui additions: `web/e2e/ui.spec.ts` walk list (and `web/e2e/walk.ts`),
  `tests/e2e/fwe2e.py run-agent` engine label, and the `test_ui` part of `tests/e2e/run.py`
  (second engine `ui-b`).

The web track starts against fixtures of `MigrationDetail` (the shape above) and does not wait
for the central.

### Shared files (one owner each, others ask)

| File | Owner | Others |
| --- | --- | --- |
| `proto/ferryway/agent/v1/channel.proto`, generated code | agent | central reads |
| `tests/e2e/run.py` | central (the `test_e2e` part) | web adds only inside `test_ui` |
| `tests/e2e/fwe2e.py` | web (`run-agent` engine label) | central uses it |
| `central/.../notify/catalog.json` | central | – |
| `web/src/i18n/locales/*.ts` | web | – |
| `dev` (`IT_PACKAGES`, new commands) | agent | central and web ask |
| `tests/e2e/compose.e2e.yaml`, `tests/e2e/Dockerfile`, `tests/e2e/fwportainer.py` | central | web asks (second engine for e2e-ui) |
| `docs/dev/phase2-design.md` | whoever changes the contract, in the same commit | – |
| `STATUS.md`, `docs/dev/acceptance-matrix.md` | integration step only | – |

The t15-branding shell (top bar, fonts) is not touched. The web track adds pages and one `NAV`
entry only.

### Order and integration

1. All three tracks start now from this commit.
2. Agent and central meet at `./dev e2e` with proofs M1–M8 (central design, "Tests"), objects
   prefixed with the branch name.
3. The web track's e2e-ui runs against the real central once the central API is merged.
4. The merge order is agent, central, web. Each is a `--no-ff` merge after its suites pass.

## Proofs to tests

The end-to-end proofs are in `tests/e2e/migration.py` (`./dev e2e`, or `FW_E2E_PART=migration
./dev e2e` alone); `tests/e2e/README.md` describes the fixture and each check.

| Proof | Test |
| --- | --- |
| M1 database stack, no hot copy, identical data | e2e `check_precopy` (`copy_source.database_none`, a cold stage 6 backup, no `migration.copy` child, `precopy.hot` false) and `check_m1_data` (files written after the pre-copy; trees on the arrival equal to the stopped ones on the old node; no `fw-copy=precopy` snapshot in the repository) |
| M2 macvlan fixed address never on two containers | e2e `AddressSampler` (both engines read twice a second across both switches; the address seen on each node, never on two); one `network.address_probe` on the arrival before each create; Go integration of the probe (`./dev go-it-migration`) |
| M3 port taken blocks at the checks, stack running | e2e `check_m3`: a listener on the arrival's host, red `ports.taken` with that port, `precopy` 409 `checks_failed`, start times unchanged; free again after a new check |
| M4 error during the switch rolls back | e2e `check_m4`: the arrival's health check fails (a marker file only the old node has), `rolled_back` with `not_healthy`, old stack healthy with its policies back, no container or Portainer stack left on the arrival, the filled volume kept, alert `migration_rolled_back`; then the same migration switches |
| M5 old node restart keeps the old stack off | e2e `check_m5`: `docker restart` of the old node's engine (daemon and agent), policy `always` on every container: no start event and policy "no" after the agent reconnected, while a control container with `always` stopped by hand starts again |
| M6 local image arrives and starts | e2e `check_switch` (an image made with `docker commit` on the old node only: `images.copy`, export and import, the same image id on the arrival, the stack runs); Go integration of export and import on 28 and 29 (each with itself) |
| M7 rounds continue, same repository, history | e2e `check_m7`: a round made before the migration runs on the new node into the same repository, every copy listed before still listed |
| M8 nothing deleted before confirmation | e2e `check_m8_before` (same container ids, volume tree, network and Portainer stack on the old node, no `stack.remove` sent there; again after M5 and M7) and `check_confirm` (`stack.remove` only after `confirmed_at`, then old containers, volume and Portainer stack gone, bind folder kept); unit `test_migration_flow.py` |

## Agent build notes (track 1)

What the agent build settled. No proto field changed. Two `RemovedObject.reason` values were
added (marked below), and the central's texts need them.

- **Where the types run.**
  - Six types live in `agent/internal/migration/`. They run through the restore executor
    (`restore.Extension` in `internal/restore/extension.go`): same slot, executed-id record,
    journal entry, `Resync` (`restore_result`), `BackupResultAck` and numbered logs.
  - `migration.copy` is a mode of the backup executor (`internal/backup/migration.go`). Its
    journal entry has kind `migration.copy` and is resent as `restore_result` (P26).
  - Neither mode, nor the agent's restart recovery, ever stops or starts a container.
- **`Hello.operation_types`** lists only the types actually wired: the dispatcher's own, the
  backup executor's (`backup`, `migration.copy`) and every type the restore executor
  registered.
- **Service containers.** All carry the restore label (`io.ferryway.restore=true`), so the
  agent's start sweep removes a leftover one.
  - The helper is the `migration-helper` subcommand. `image-relay` is restic's
    `--stdin-from-command` command.
  - The ARP probe is written in Go: an `AF_PACKET` socket sends an RFC 5227 ARP probe (sender
    0.0.0.0), as `arping -D` does in spike M2. No `arping` binary is needed.
- **`migration.check` paths.** Only a malformed path is rejected at acceptance (relative, not
  clean, NUL, too long). The others are answered as states, so the user sees why:
  - a path on the fixed system list (stage 4: `/etc/localtime`, `/run`, `DockerRootDir`, ...)
    is `SYSTEM`;
  - any other path the stage 10 rules refuse (protected, `:` or `,`) is `UNSUPPORTED`, and so
    is a path that crosses a symlink.
- **`migration.copy` HOT** is bounded at 24 h (the contract table). Past it the copy stops
  with `copy.failure = DOWNTIME_LIMIT` and outcome `TIMED_OUT`; the stack keeps running.
- **`enable_ipv4`** is filled from API 1.48, the minimum Engine; below it, it is left unset.
- **References.** A reference is compared in its familiar form with its tag (`nginx` is
  `nginx:latest`). The names pass 1 reads come from:
  - `manifest.json` `RepoTags`;
  - the `repositories` file;
  - `index.json` `io.containerd.image.name`;
  - `org.opencontainers.image.ref.name`, only when it is a full name.
- **`stack.remove`.**
  - A container of the project outside the hold is `KEPT` with reason **`not_held`** (new).
  - An Engine refusal other than "in use" is `KEPT` with reason **`remove_failed`** (new), and the
    operation is `FAILED` (`DOCKER`) after the other objects.
  - Containers are removed without `-v`, so their anonymous volumes stay. A listed volume
    counts as the stack's when it has the project label, is mounted by a container of the
    hold (the hold records them), or has the migration label.
  - A repeat after a lost result is accepted while the hold is `released` by `pruned`. It
    reports `ALREADY_GONE`.
  - The object list is journaled (`Entry.plan`) before the first removal.
- **Free space for images** counts on the smaller of `DockerRootDir` and `/var/lib/containerd`,
  when the second exists.
- **Evidence.** These ran on Engine 28.0.4 (classic store) and on 29.10.0 (containerd store),
  each in Docker-in-Docker:
  - `./dev go-it-migration`: export and import through the repository, the refusals of
    pass 1, a macvlan with auxiliary addresses recreated identical from the source check, the
    ARP probe before and after the stop, port holders (container, listener, restart policy,
    missing address), names, bind folders, sizes, free space, the `RELOCATE` stop with policy
    "no", `stack.remove` and its repeat, and the policies put back;
  - `./dev go-integration-backup`: `migration.copy` HOT tags and a FINAL copy on a stopped
    stack.

## Build notes (central track)

Where the central build differs from the text above; each is the smaller or safer choice.

- **No foreign keys or check constraints on existing tables.** `operations.migration_id`,
  `backup_copies.migration_id`, `stack_key_claims.migration_id` are plain indexed or nullable
  columns, and "`hot` only with `copy_kind = 'migration'`" is kept in code. As in revisions
  0010 to 0012, adding either would rebuild the table on SQLite, which runs the `ON DELETE`
  actions of the tables that refer to it. `stack_migrations` keeps its own keys to `stacks`,
  `nodes` and itself; its copy and operation ids are plain columns (copies and operations are
  purged on their own schedule).
- **Children are scoped by owner.** The restore's child machinery (`restores/children.py`)
  now selects by type *and* owner: restore children have no `migration_id`, migration children
  have one, so the two services never take each other's `restore.*` or `stack.*` children.
- **`migration.copy` is a migration child**, not a stage 6 backup: its items are every volume
  and bind of the stack (excluded ones too, owner question 14), it never stops or starts, and
  its result is recorded as a `migration` copy whose metadata snapshot is written by the
  backup service (`BackupService.write_metadata`, retried like any `meta_pending` copy).
  `migration.copy` and `image.export` join the stage 5 write types; the other new types and
  the four stretches join the types refused a grant.
- **The two agent checks run one after the other**, `migration.source.check` first: the
  arrival check's networks and sizes come from it.
- **Requests that wait for a node** (confirm, "start on the old node anyway") wait at most
  45 s for its inventory, as stage 10's "start anyway"; the stretches' own rechecks wait 3 min.
- **Alert texts.** `migration_rolled_back` (high, one-shot) and the `stack_not_restarted`
  title variant `titleMigration` are in `notify/catalog.json`; the web catalogs must carry
  the same texts (`alerts.events.migration_rolled_back`, `alerts.events.stack_not_restarted.
  titleMigration`) or the web catalog test fails.
- **Retention.** A copy of a migration that is not final is `migration_pending`; image copies
  keep the newest copy of each image reference the stack's components still use, plus those of
  an open migration and pinned ones.

## Integration notes

What the integration of the three tracks (branch `p2-integration`) changed, each found by the
merge or by the end-to-end test:

- **Web catalogs:** the alert texts `migration_rolled_back` and the `stack_not_restarted` title
  `titleMigration` added in English and Italian (the central's `notify/catalog.json` is
  generated from them).
- **Repository never created:** a stack that was never copied has a repository row that was
  never initialised. The checks read it as `unreachable` (red); it now counts as ready (the
  first copy creates it), `missing` and `password_mismatch` get their own outcome, and the
  pre-copy opens the repository before a hot copy, as a backup does.
- **Protobuf maps:** `IpamPool.aux_addresses` is the first map in the inventory, and the source
  check carries network options and labels as maps. The inventory limit check and `plain()`
  iterated a map as a list of messages and failed (the node's inventory was refused); maps are
  now checked entry by entry and rendered as objects.
- **Check row params** now match the table above: ports `{port, protocol}` (was the text
  `8080/tcp`), `from_arch`/`to_arch`, the macvlan `candidates` inside each item, the disk sizes
  at row level, and `services` (the containers using each image) in the `images.copy` items.
- **Rollback on the Portainer route:** after the Portainer `DELETE` the rollback now also
  sends `stack.remove` with the arrival stop's hold. The hold was never pruned, and once a later
  switch recreated the stack on that node every backup of it was refused as held.

## Review fixes (16 Dec, on `p2-integration`)

From the review of the integrated branch. Each has a test in `central/tests/test_migration_safety.py`
unless noted.

- **Portainer still deploying (C4).** Portainer 2.45 answers the create before `compose up` has
  run (stack `Status` 3; stage 10, `portainer/client.py`). The migration now reuses stage 10's
  wait, moved to `portainer/settle.py` (`settle_stack`, shared by both services): after the
  create, the switch waits while the stack is deploying, at most `portainer_deploy_wait` (5
  minutes or the stack's health timeout). Failed (4) or gone: rollback `recreate_failed`. Still
  deploying or unreadable: `rollback_failed`, reason `portainer_deploy_unknown`, nothing started
  on the old node. The same wait gates the rollback's arrival stop whenever a create went out
  (unknown: `rollback_failed`), and "Start on the old node" asks Portainer once, without waiting
  (refused `portainer_deploying` unless failed, gone or deployed; a stack not found by name
  counts as gone only `portainer_deploy_wait` after the create).
- **Lost create answer.** A create whose answer was lost is not sent again until Portainer
  surely stored none: the retry waits for the name for `portainer_deploy_wait` after the first
  create (stage 10's `trust_after` rule). A first create refused with 409 made nothing:
  the arrival stays untouched.
- **Nothing created, nothing touched.** `arrival_touched` is set when the create goes out
  (Portainer route) or the recreate is sent (agent route), and cleared when the recreate's
  answer shows it made nothing (never sent, or `RECREATE_NOTHING_CODES` with no container listed,
  stage 10's rule), also after a central restart. A Portainer stack is looked up by name in the
  rollback only when this migration sent a create. A name taken by someone else after the checks
  rolls back without any stop, delete or `stack.remove` on the new node.
- **Rollback blocked by what stays on the new node.** A Portainer `DELETE` that fails (a start or
  redeploy in Portainer would run the stack on both nodes) or a `stack.remove` answering
  `running` now ends `rollback_failed` instead of starting the old node. `hold_missing` after an
  arrival stop that found nothing (`STACK_UNKNOWN`, trusted only once Portainer settled) is
  harmless and does not block.
- **Incomplete final copy.** A final copy with unreadable files (restic exit 3, `complete=false`)
  rolls back with `final_copy_incomplete`: C3 restores with `--delete`, which would remove those
  files on the new node, and the confirmation would then remove the old volumes.
- **Admin-closed C1 stop.** A stop whose outcome stays unknown and that an administrator closes
  may have left the stack held (policy "no", a RELOCATE hold never ends by itself). As stage
  10's `stop_unknown`: the child is kept as a possible hold, the switch ends `rollback_failed`
  with reason `origin_stop_unknown` and the alert `stack_not_restarted` (`stop_outcome_unknown`).
  "Start on the old node" sends `stack.start` HELD with that hold and, when the agent has no
  such hold, the stack's containers by name (the agent's listed fallback).
- **`rollback_failed` exits.** New action "Retry the stop on the new node"
  (`POST /migrations/{id}/arrival-stop`, admin role, no step-up: a stop), a standalone
  `stack.stop` RELOCATE with `set_restart_policy_no`; not while the central is held after a
  recovery (the stack there may then be the live one). "Start on the old node" now also refuses
  (`arrival_restart_policy`) while a container of the key on the new node has a restart policy
  other than "no" (the remnant rule of `inventory/apply.py`): Docker starts an `always`
  container again when its daemon restarts, even after a manual stop, and `unless-stopped` and
  `on-failure` restart a container that exits with an error, the usual `not_healthy` case
  (Docker documentation, "Start containers automatically",
  https://docs.docker.com/engine/containers/start-containers-automatically/, read 16 Dec). So
  "Retry the stop" (policy "no") is in practice the step before the start; under a recovery
  hold the policy is set by hand on the node. The
  migration stays `rollback_failed` until that start is healthy (it was set `rolled_back` at
  once before). No remnant claim is opened on the new node: the RESERVED claim of the same node
  and key is still open (one open claim per node and key), and a remnant claim that outlived a
  later successful switch would make the remnant stop act on the live stack.
- **"Remove what was left" on the Portainer route** deletes the migration's Portainer stack on
  the new node before `stack.remove`, and clears the ledger entry (since 22 Dec as part of the
  accepted operation, see "Which Portainer stack is deleted").
- **Copies kept after a return or a confirmation.** The copy made before "back to the old node"
  is the only copy of what the new node wrote since the switch: it is in use (kept) while the
  returned migration's stack is still on the new node, and it and the final cold copy of a
  confirmed migration then count as manual copies in the retention plan
  (`maintenance.plan.migration_context().regular`; owner question 12). Unit test in
  `test_migration_units.py`.
- **Idle sweep.** With no migration outside a final state and no child of one active or
  unknown, the 2-second migration sweep reads once in a deferred SQLite transaction
  (`SQLITE_READ_ONLY`), which does not queue at the engine's write gate, and its own transaction
  commits only when it changed something. The test holds the gate and fails without the change.
- **Alert.** `migration_rolled_back` ("the stack runs on {node} again") only when the old node's
  start was healthy (or the stack was not running before).
- Checked and not changed: `networkDifferences` compares auxiliary addresses only when the
  central gives them, so a description from an older copy (none) still matches a network that
  has some (Go test `TestNetworkDifferencesAuxAddresses`).

## Back to the old node, with its data

Owner decision of 17 Dec: "back to the old node" copies the data written on the new node back to
the old one, box ticked by default. Two rules hold at every point: the stack never runs on both
nodes, and the last write is never the only copy at risk: the new node's volumes stay untouched
until "Remove what was left", and the copy of them is in the repository before the old node's
data are overwritten.

### Sequence

| Step | Node | What | Why it is safe |
| --- | --- | --- | --- |
| `recheck` | both | both connected; a fresh inventory of the old node has the stack, not running; no other stack of Ferryway uses that key there | nothing changed yet |
| `stop_new` | new | `stack.stop{RELOCATE, policy no}` | from here the stack runs nowhere; the hold keeps it stopped, also after a reboot |
| `copy` | new | `migration.copy{FINAL}` under that hold; it must be complete; limit: the stack's maximum downtime less the time since the stop | every write is in it: nothing runs |
| `data` | old | `restore.data` of that copy over the old volumes and folders, files deleted on the new node included | the old stack is still held by C1's stop; the final copy of the switch is the old state |
| `switch_back` | - | identity to the old node, the new node's key becomes a `remnant` claim; backups waiting for the new node go to the old one | a start of the stack on the new node from now on is stopped again |
| `start_old` | old | `stack.start{HELD}` with the restart policies it had before the switch | the new node is held |

With `copy_first` false, `copy` and `data` are skipped.

### Way back

A failure of `copy`, `data`, or a start on the old node that was never delivered undoes the
return: the identity goes back to the new node if it had moved, and the stack starts there again
from its own volumes, which nobody touched. The state is `pending_confirmation` with
`failure_reason`. This is the step `rollback` of the stretch.

| Failure | Behaviour | State after |
| --- | --- | --- |
| Recheck refused | nothing changed | `pending_confirmation` |
| `stop_new` failed, nothing held | the agent started again what it had stopped | `pending_confirmation`, `return_stop_failed` |
| `stop_new` failed, but held | way back | `pending_confirmation`, `return_stop_failed` |
| `stop_new` unknown, closed by an administrator | no automatic start; critical `stack_not_restarted` (`return_stop_unknown`); `can.start_new` | `pending_confirmation`, `arrival_healthy` false |
| `copy` failed, incomplete or over the downtime limit | way back | `pending_confirmation`, `return_copy_failed` |
| `data` failed | way back; the old node's data are partly overwritten: `origin_data = "partial"` | `pending_confirmation`, `return_data_failed` |
| `start_old` never delivered (old node offline) | identity back to the new node, way back | `pending_confirmation`, `origin_start_failed` |
| `start_old` not healthy | the stack is on the old node; critical `stack_not_restarted`; `can.start_origin` | `returned`, `origin_healthy` false |
| The way back's start not healthy | critical `stack_not_restarted` (`arrival_not_healthy`); `can.start_new` | `pending_confirmation`, `arrival_healthy` false |
| Central restarted | the stretch goes on from its last finished step | – |

`origin_data = "partial"` is stored when the `data` operation is sent, not when it fails. While
it is set, a return with `copy_first` false is refused (`origin_data_partial`): the old node
would start with half of one state and half of another. A new return with the data is allowed. The
copy made by the return and the switch's final copy are kept as long as the migration is open.

### The new node is lost

The new node counts as lost when it is revoked, deleted, or has not been connected for more than
one day (the rule of the old node, question 20), and this central has itself been up for 15
minutes. The user has two ways out of `pending_confirmation`, both to the old node:

- **`return` with `arrival_lost: true`** (flag `can.return_lost`): no stop, copy or data step on
  the new node. The dialog must say plainly that what was written there since `switched_at` is
  not on the old node, and that the new node must not come back with the stack running: Ferryway
  stops the stack there as soon as the node connects again. Only the old node is locked. The
  new node's key becomes a `remnant` claim marked "not reachable", which is what stops it. When
  `origin_data` is `partial`, the old data are first written again from the return's copy. The
  end state is `returned`.
- **Then a restore from a copy** of the stack, as any restore: `returned` is final, so restores
  are allowed again. The copies made on the new node since the switch are in the stack's list.

From `rollback_failed` the same exit is `start-origin` with `arrival_lost: true` (flag
`can.start_origin_lost`): the stop on the new node is not asked for, and its key becomes such a
`remnant` claim if something may have been created there.

"Close without cleaning up" keeps its meaning (the **old** node is lost) and is also possible in
`rollback_failed`.

Which claims are open: in `pending_confirmation` the old node's key; after `switch_back` the new
node's key; after a way back that had moved the identity, the old node's key again. So an
inventory that shows the stack running where it must not leads to a stop at every point.

### Fields and codes for the web

- Alert `stack_not_restarted`, variant `migration`, new reason codes: `return_stop_unknown`,
  `arrival_not_healthy`, `origin_waiting` (the start on the old node waits for the node to
  connect: it is sent for up to 12 hours), `arrival_waiting` (the same on the new node),
  `recovery_hold`. The params of
  the three migration alerts carry `migration_id`, `from_node` and `to_node` (names).
- `left` and `prepared` stay filled in final states: what was kept and why. `kept[].reason`:
  `bind`, `external_network`, `image`, `compose_folder`, `in_use`, `other_instance` (a Portainer
  stack left alone because the node is now an environment of another Portainer), `not_removed`.
- Check rows: `items.changed` (yellow, `items`: names; pre-copy again before the switch),
  `disk.unknown` with `items` naming what could not be measured (file systems, or volumes and
  folders whose size could not be read), `macvlan.parent_missing` with `candidates`. A chosen
  parent is taken back in the page; the next check offers the interfaces again. The network is
  created with the parent the agent answered for that choice.
- `blocked_by` (detail, only in `rollback_failed`, else null): what keeps the old stack stopped.
  `arrival_running`, `arrival_stop_failed` (it may still run on the new node),
  `portainer_deploying`, `portainer_stack_left` (Portainer may start it there),
  `origin_stop_unknown`, `origin_stop_failed` (the old node). The first two become null once
  "Retry the stop on the new node" worked: only then the stack is known to be stopped there. `failure_reason` is
  `portainer_deploy_unknown` also when the undo finds Portainer still deploying.
- `stopped_at` and `downtime_ms` are null from the start of a switch until its own stop.
- A digest reference that cannot be pulled and is not on the new node: `images.digest_unavailable`
  (red).

## Open points closed by the central (22 Dec)

- **One frame's error no longer ends the agent's connection** (`channel/contain.py`). It is
  logged by type and place in the code only (the text of an exception can hold what the frame
  carried). What the agent sends once per connection is handled again in the background after 2,
  10 and 30 s, then every minute, until it succeeds or the connection ends: `OperationResult`,
  `OperationAccepted`, `OperationRejected`, the `Resync` (per service) and each `Resync` entry (one
  bad entry does not keep the node's queue back). After the third failed retry of a result the
  operation becomes `unknown` (`result_not_stored`), which the next `Resync` or an administrator
  resolves; before, containing the error alone would have left it `running` for ever, since the
  agent resends a result only on a new connection. The other frames are repeated by the agent
  or not needed. Tests: `test_frame_containment.py`.
- **A finished step is never forgotten.** `advance` cleared the current child before storing what
  follows from its result. An error or a restart in between ran the step again: a second copy
  (the first snapshot had no catalog row), or a second stop on the old node, which finds nothing
  running, so that a later rollback would not start the stack. A restart right after the stop
  ended the switch as "nothing changed" with the stack left stopped. The child is now noted with
  its position (`result.handling`: step, rollback phase) and handled again if the position has
  not moved. A blocked rollback no longer stores the phase that starts the old node.
- **Snapshots without a catalog row** (`migration/copies.py`, `BackupService.adopt_orphan`). The
  snapshot of a finished `migration.copy` becomes that migration's copy: `hot` unless a final
  copy succeeded, incomplete without the agent's result. The snapshots of a finished
  `image.export` become image copies; one the result does not name has no reference and goes at
  the first cleanup after the migration. While the operation is open or unknown they wait: an
  export writes its first snapshot minutes before its result, and a scan in between raised a
  false "unknown copy" alert. Retention: kept while the migration is open, then only the copies
  of `migration_context().regular` count. An adopted backup now keeps its `migration_id` and
  `restore_id` too.
- **Purge.** The operations (stretches, children, checks and the backups of a stretch) of a
  migration final for 180 days are deleted hourly with their steps and logs. An open migration
  keeps all of its own, however old, and so does one with an operation still open or `unknown`.
  The `stack_migrations` row stays: retention reads from it which copies count, and it is the
  stack's history. (The central design planned to expire it too.)
- **`restore.stack.check` on the agent route** is now sent after `migration.check`, when a copy of
  the current definition version has its metadata snapshot. `unsafe_setting` and `stack_exists`
  are red rows before the stop instead of a rollback after it. Before the first pre-copy an
  image the node does not have yet is expected: the agent looks for the unsafe setting and the
  existing stack first, so both are found then too, and a missing image gives no row. `stack_exists` looks at containers only (agent `recreate.go`), so the
  volumes, networks and images prepared by this or an earlier attempt do not trigger it.
- **Alert `stack_not_restarted`, variant `migration`:** its own texts (`alerts.migrationReasons`,
  exported as `reasons.migration`), with the new codes `portainer_deploy_unknown` and
  `return_not_healthy`.
- **Pipes of a killed restic or rclone** (`subprocesses.py`). `kill` closes them after the exit
  (`Process.wait()` does not wait for them); `start` lets a cancelled start end first, because
  asyncio goes on connecting the pipes of a process whose start was cancelled and nobody closes
  them (CPython 3.13, `asyncio/base_subprocess.py`, `_connect_pipes` and `close`). Every restic
  and rclone of the central goes through both. Tests: `test_subprocess_cancel.py`.
- **Not changed:** no remnant claim on the new node after `rollback_failed` (owner question 47,
  accepted); the generic secrets crawl has no migration in its flow, and the Portainer-route flow
  test and the e2e check the migration's answers for the definition's values instead.

## What the migration finds of its own, and what it deletes (22 Dec)

**What the migration finds of its own** (`migration/arrival.py`)

- A volume or folder is noted in the ledger as filled when a `restore.data` of the pre-copy or
  of the switch ends, also failed or cancelled: every item the agent began to write, or all of
  them when the outcome is not known. An item refused because it was not empty is never noted:
  what is there is somebody else's. (The note is made from the result, not when the operation is
  sent, for this reason.)
- `overwrite_nonempty` is sent for filled ledger items only. Accepting a pre-copy, which needs
  every yellow row accepted, takes the items of the `earlier_attempt` rows into the ledger.
- A volume that was there, empty, has no label of the migration. Once in the ledger as filled it
  is `own` in the checks (`earlier_attempt` for a later attempt), though the agent says "not
  empty".
- Only networks the migration created itself are named in "Remove what was prepared".

**Which Portainer stack is deleted**

The three deletions (phase D, rollback, "Remove what was left") follow one rule:

1. The node must still be linked to the Portainer instance noted for the stack
   (`origin_portainer_instance_id`; for the new node the `instance` of the ledger entry or of
   the result). If not, nothing is asked of Portainer. Phase D goes on and lists the stack in
   `left.kept` with `other_instance` (refusing would leave the migration open for good); "Remove
   what was left" is refused (`portainer_other_instance`) with nothing removed, because the
   remnant claim that stops a stack started there again closes with its containers; the rollback
   stops in `rollback_failed` with its alert, because that stack may start on the new node.
2. The stack is read by its number, and must have the project's name (any case) and the node's
   environment. Otherwise, or when the number is gone, it is looked up by name on that
   environment. None: it is gone. More than one: nothing is deleted, `portainer_ambiguous`.

"Start on the old node" cannot ask an instance the node is no longer linked to whether it still
deploys: it is refused (`portainer_deploying`) until the longest time a deploy can take has
passed, then the new node's own inventory decides, as always.

**The administrator's actions in the audit log.** Each accepted action writes one row, in the
accepting transaction, with user, name and address: `migration.plan` (also "Try again", with
`retry_of`), `.choices`, `.check`, `.precopy`, `.switch` (with the accepted warnings), `.cancel`,
`.portainer_retry`, `.confirm`, `.retry_cleanup`, `.return`, `.start_origin`, `.start_new`,
`.arrival_stop`, `.remove_prepared`, `.close_without_cleanup`. `migration.portainer_deleted`
names who asked for the removal. A refused request writes no such row, spends no code and
deletes nothing.

## Last defects of the review, on the central's side (22 Dec)

Tests: `test_migration_review.py`, `test_migration_revision.py`.

- **Confirmation with run-once containers (F12, F33).** The gate asked for every container to be
  `running`. Now it follows the agent's rule. The inventory has no exit code: when some containers
  are `exited` with policy `no` or `on-failure`, the rest run well and at least one runs, the new
  node is asked with `stack.start` in `check` mode (it starts nothing), as the switch's step
  `health` does. The request waits at most 45 s for it. One-off containers do not count.
- **Network settings (F23).** Labels and driver options reached `operations.result` and `preflight`
  as base64. The result keeps name, driver, external and containers; the exact settings go
  sealed into `stack_migrations.network_specs` (`migration/specs.py`). Between the result and
  that row they are in memory only: a restart in between runs the checks again, as before.
  Revision `stack_migrations` also cleans the results an earlier build of it wrote.
- **`image.export` is not trusted (F25, `migration/images.py`).** Only requested references count,
  once each, and all of them must be there. Each snapshot must be listed in the repository with
  this operation, `fw-kind=image`, the stack and the node, and must not be the data or metadata
  of any copy. Otherwise the pre-copy fails (`image_failed`), nothing is loaded on the new node,
  and the alert "unknown copy" is raised.
- **Disk check (F31).** The agent adds up what it is sent for each file system; the central takes off
  the images that are not copied, and what this migration or an earlier attempt wrote in a volume
  or folder that is still filled. That is what the agent said was there after `restore.data`
  (`total_bytes`; of an item stopped partway, `bytes_restored`), never the size planned.
- **Items left out of the backups (F35).** For a stack without a database a fresh copy that lacks a
  volume or folder is not used: the pre-copy makes a hot copy with all of them. A database stack
  is never copied hot (P9): the yellow row says how much is copied inside the stop.
- **Loaded images (F38).** The ledger notes the image's id on both nodes. A tag that still names
  that image is `present`, for the accept and for a second pre-copy, which no longer copies it.
- **Blocked undo (F40)** and **stop time of a second switch (F43)**: "Fields and codes for the web".
- **What stays on the old node (F41, `migration/left.py`).** `left.kept` lists bind folders, external
  networks, images, the Compose folder (not Portainer's own) and each object the agent kept, with
  its reason. The objects of a removal that failed are kept too, and joined to the repeat's.

## Open points (technical, for the build)

1. The ARP probe was proven across a Linux bridge between dind nodes, not across a physical
   switch (agent open point 2). The order of the steps stays the main guarantee.
2. Closed: `image-relay` framing and the two-pass import pass on 28.0.4 and 29.10.0, each engine
   with itself and across the two stores, both ways (`./dev go-it-migration-cross`).
3. The classic store's export is not byte-stable: a repeated export re-uploads part of it.
4. A system containerd under `/var/lib/containerd` was not present in the spikes.
5. `Endpoint.PublicURL` is read from Portainer source, not from a running instance: build test.
6. A real host reboot is not tested for M5 (a dind daemon restart instead).
7. macvlan between two dind nodes in the e2e harness may need a shared bridge as parent.
8. `restic restore --overwrite if-changed` for C3 is not adopted (`always` stays); a build
   measurement may propose it later.
9. Anonymous volumes in phase D: the agent tells them apart by the stack containers' mounts.
10. Closed: `image.import` recognises its own image by content (the tar's configuration digest on
    the classic store, its manifest digest on the containerd store): no `replace_tag`, no second
    load. One limit in `phase2-agent-design.md`, "Open points closed", 1.

Closed by the merge: Portainer delete and same-name behaviour (P21), Compose adoption of a
labelled volume (P22), and the port probe without host networking (P20).

## Fields the web also reads (web track, 22 Dec)

Beside "Fields and codes for the web" of the return's section. The central sends them all since
23 Dec; for a migration made before, the page falls back as the last column says.

| Field | Where | Meaning | Without it |
| --- | --- | --- | --- |
| `precopy.data_ms` | detail | how long the pre-copy's `data` step took: the estimate of the same step of the switch | the times of the step while the stretch shown is the pre-copy, then no estimate |
| `items` of `macvlan.addresses_kept` as `{network, ips: [address]}` | check row | the addresses the switch probes | the network names |
| `items` of `copy_source.items_not_in_copy` as `{name, size (bytes)}` | check row | how much is first copied inside the stop | the names |
| step `stop_new` in state `skipped` | steps of a return with `arrival_lost` | nothing was stopped on the new node | the page says that the stack is stopped there |
| `stopped_at` null until C1 of the running switch has ended | detail | when this stop began | a stop time is ignored while the step `stop` is pending or running |

## Owner questions (defaults adopted)

One list, merged from the three designs (A = agent, C = central, W = web, with their numbers).
Each default is in force in this contract.

1. **Passaggio solo a mano** (C2, W1). Default: parte al clic «Passa a {nodo}» dopo la
   precopia, con nome dello stack e 2FA; nessun passaggio automatico.
2. **2FA** (C3, W2, W3). Default: precopia con conferma semplice; nome + 2FA al passaggio, al
   ritorno, alla conferma finale, a «avvia sul vecchio nodo», a «chiudi senza pulire».
3. **Stack con database senza copia a freddo** (A9, C1). Default: in precopia un backup
   normale con fermo e riavvio, dopo un giallo da accettare; mai copie a caldo.
4. **Tempo massimo di fermo nel passaggio** (C4). Default: il limite dello stack vale dal fermo
   alla fine della copia finale; se lo supera, ritorno indietro automatico.
5. **Precopia più vecchia di 24 ore al passaggio** (C5, W14). Default: si propone «Rifai la
   precopia», senza obbligo.
6. **Stack non esprimibile come stack Portainer** (C6). Default: lo ricrea l'agente, giallo
   da accettare. Alternativa: rifiutare.
7. **Cosa resta sul vecchio nodo dopo la conferma** (A7, C7, W16). Default: si eliminano stack
   Portainer, container, volumi e reti del progetto; restano cartelle in bind, reti esterne,
   immagini e cartella del Compose, elencate.
8. **Margine di spazio** (A3, C8, W10). Default: dati + 10 % + 1 GiB; immagini contate il
   doppio; spazio non misurabile = giallo.
9. **Copie a caldo a migrazione fallita o annullata** (C9). Default: spariscono alla chiusura,
   con qualsiasi esito.
10. **Promemoria dei 7 giorni** (C10, W12). Default: un solo avviso aperto fino a conferma o
    ritorno, più il badge dei giorni.
11. **Sospensione dopo un recupero** (C11). Default: rifiutate nuove migrazioni, precopia,
    passaggio, ritorno, conferma e pulizia; resta solo «avvia comunque sul vecchio nodo».
12. **Copia finale a freddo dopo la conferma** (C12). Default: regole normali di conservazione.
13. **Copie delle immagini** (C13). Default: si tiene la più recente di ogni immagine ancora
    usata dallo stack.
14. **Volumi e bind esclusi dai backup** (C14). Default: la migrazione li copia comunque, senza
    scelta per elemento.
15. **Stack spento al momento della migrazione** (C15). Default: migrabile con giallo; sul
    nuovo nodo viene acceso.
16. **Ripristini durante una migrazione aperta** (C16). Default: rifiutati finché non si
    conferma o si torna indietro.
17. **Dati del nuovo nodo con «torna al vecchio nodo»** (C17). Deciso il 17 dic: tornano sul
    vecchio nodo, casella attiva di serie.
18. **Nuovo avviso `migration_rolled_back`** (C18). Default: aggiunto, gravità alta.
19. **Portainer irraggiungibile al passo C4** (C19). Default: attesa massima 30 minuti, poi
    ritorno indietro.
20. **«Chiudi senza pulire» con il vecchio nodo perso** (C20, W8). Default: solo se il nodo è
    revocato, eliminato o irraggiungibile da più di un giorno; nome e 2FA.
21. **Voce di menu «Migrazione»** nel gruppo Lavoro dopo Ripristino (C21, W4). Default: aggiunta.
22. **Migrazione abbandonata** (C22). Default: annullata da sola dopo 30 giorni senza azioni;
    controlli non seguiti da precopia entro 24 ore annullati allo stesso modo.
23. **Annullare durante il passaggio** (C23). Default: possibile dal fermo fino al ripristino e
    alla sonda degli indirizzi, e durante l'attesa di Portainer (fa il ritorno indietro); dopo la
    creazione dello stack no.
24. **Annullare prima del passaggio** (W7). Default: volumi, reti e immagini preparati restano
    sul nodo d'arrivo, con «Rimuovi quanto preparato» (nome dello stack).
25. **Gialli aggiunti** (W9). Default: immagini da copiare, database con copia vecchia, database
    senza copia, spazio non misurabile, definizione letta da Docker, più quelli dell'agente
    (porte di container fermi, rete host, tag spostato, tag già presente, rete «stesso parent»
    inattiva, indirizzi non sondabili), ognuno da accettare.
26. **Controllo porte e interfacce senza privilegi nuovi** (A1). Default: lettura di
    `/proc/1/net` e `/sys/class/net` dell'host dal container di servizio, in sola lettura e
    senza rete. Alternativa: container in rete host.
27. **Sonda ARP sugli indirizzi fissi** (A2). Default: sì, solo IPv4, dopo il fermo sul vecchio
    nodo; IPv6 e ipvlan L3 gialli «non controllati».
28. **Tag spostato nel registry** (A4). Default: giallo; si copia l'immagine del vecchio nodo
    invece di scaricare la nuova.
29. **Tag già presente sul nodo d'arrivo con un'altra immagine** (A5). Default: rosso se un
    container lo usa, altrimenti giallo; accettato, il tag passa all'immagine copiata.
30. **Bind di un singolo file** (A6). Default: rosso finché il file non esiste sul nodo di
    arrivo; l'utente lo copia a mano.
31. **Porta dichiarata da un container fermo sul nodo d'arrivo** (A8). Default: rosso se la
    politica è `always` o `on-failure`, giallo negli altri casi.
32. **Container in rete host sul vecchio nodo** (A10). Default: giallo da accettare.
33. **Immagine locale ricostruita dopo l'avvio del container** (A11). Default: rosso; l'utente
    ridistribuisce lo stack sul vecchio nodo prima di migrare. Cambiato rispetto alla proposta
    dell'agente: la conferma «copia la build attuale» non c'è nella prima versione.
34. **Riprova dopo un ritorno indietro: cartelle e volumi già riempiti** (A12). Default: verdi se
    scritti da questa migrazione, gialli se scritti dal tentativo precedente, rossi gli altri
    (le specifiche dicono rosso per ogni cartella non vuota).
35. **Nuova operazione distruttiva `stack.remove`** (A13). Default: aggiunta, limitata a uno
    stack fermo con hold `RELOCATE` (o ai soli avanzi etichettati della migrazione), mai
    immagini, bind o oggetti di altri stack. Non è nella tabella delle operazioni fisse.
36. **Controlli del nodo d'arrivo con nomi e percorsi dal centrale** (A14). Default: accettati
    in sola lettura con le regole dei percorsi della fase 10; risposte solo di stato.
37. **Scheda «Migrazioni» in Panoramica** (W5). Default: visibile solo con almeno una
    migrazione aperta.
38. **Indirizzo nel promemoria del reverse proxy** (W6). Default: Public IP dell'ambiente
    Portainer; se manca, «non noto a Ferryway» e il nome del nodo. Alternativa: un campo
    indirizzo sul nodo.
39. **Procedura guidata da telefono** (W13). Default: utilizzabile, pulsanti pericolosi in fondo.
40. **Macvlan con interfaccia di nome diverso** (W15). Default: nessuna preselezione, anche con
    un solo candidato.
41. **Pulsante «Migra su un altro nodo»** nell'intestazione della pagina dello stack (W17).
    Default: intestazione.
42. **Dopo «torna al vecchio nodo» lo stack sul nuovo nodo resta fermo e intatto** (W11; la
    proposta del centrale lo rimuoveva subito). Default: resta, con «Rimuovi quanto rimasto su
    {nodo}» (nome + 2FA), perché i container possono avere dati scritti dopo il passaggio.

Added by the review fixes (16 Dec):

43. **Copia finale con file illeggibili.** Default: ritorno indietro automatico
    (`final_copy_incomplete`), mai un giallo da accettare.
44. **Copia fatta prima di «torna al vecchio nodo».** Default: tenuta finché lo stack resta sul
    nuovo nodo (fino a «Rimuovi quanto rimasto»), poi regole normali come una copia manuale.
45. **Copia finale a freddo dopo la conferma** (precisa la 12). Default: contata come copia
    manuale nelle regole di conservazione.
46. **«Fermalo di nuovo sul nuovo nodo»** (nuova azione in `rollback_failed`). Default: solo
    ruolo amministratore, senza nome e senza 2FA (è un arresto); non disponibile durante la
    sospensione dopo un recupero.
47. **«Avvia sul vecchio nodo» con container dello stack sul nuovo nodo.** Default: rifiutato
    finché un container dello stack lì ha una politica di riavvio diversa da «no» (si usa
    «Fermalo di nuovo», o durante la sospensione dopo un recupero la si cambia a mano); non si
    apre una rivendicazione «remnant» sul nuovo nodo.
48. **Arresto sul vecchio nodo chiuso da un amministratore con esito sconosciuto.** Default:
    `rollback_failed` con avviso, nessun avvio automatico; «Avvia sul vecchio nodo» rilascia
    l'hold o avvia i container per nome (come la fase 10).
49. **Portainer ancora in distribuzione alla fine dell'attesa** (5 minuti o il tempo di salute
    dello stack). Default: `rollback_failed`, decide l'amministratore (come la fase 10,
    decisione del 1 dic).
50. **«Rimuovi quanto rimasto» con Portainer che non elimina lo stack.** Default: rifiutato,
    nulla rimosso; si riprova.
51. **Eliminazione Portainer fallita o stack ancora acceso nel ritorno indietro.** Default:
    `rollback_failed` invece di riavviare il vecchio nodo.

Added with the open points of the central (22 Dec):

52. **Storico delle migrazioni.** Le operazioni di una migrazione chiusa si eliminano dopo 180
    giorni, come le altre. Default: la riga della migrazione (nodi, stati, date) resta senza
    scadenza, perché la conservazione vi legge quali copie contano.
53. **Definizione che l'agente rifiuterebbe di ricreare** (impostazione non sicura, o stack o
    container già presente sul nuovo nodo). Default: rosso già nei controlli, a stack acceso,
    invece di un ritorno indietro dopo il fermo.

Added with the review fixes (22 Dec):

54. **Ritorno con i dati che non riesce** (copia o ripristino falliti). Default: lo stack riparte
    da solo sul nuovo nodo, che non è stato toccato; si può ritentare.
55. **Nuovo nodo perso prima della conferma.** Default: perso se revocato, eliminato o
    irraggiungibile da più di un giorno (come la 20); «Riavvia sul vecchio nodo» con nome e 2FA;
    al suo rientro lo stack sul nuovo nodo viene fermato.
56. **Vecchio nodo che non risponde subito prima della creazione sul nuovo.** Default: entro 3
    minuti, poi ritorno indietro: non si crea lo stack senza sapere che l'altro è fermo.
57. **Attesa del vecchio nodo per il riavvio** (ritorno indietro con il nodo scollegato). Default:
    l'avvio resta in attesa fino a 12 ore, con un avviso dopo 5 minuti.
58. **Ambiente passato a un altro Portainer durante la migrazione.** Default: lo stack nel vecchio
    Portainer non si tocca, la pulizia prosegue e lo elenca tra le cose rimaste.
59. **Dimensione di un volume che non si riesce a leggere.** Default: riga gialla da accettare, con
    il nome del volume; non blocca la precopia. Alternativa: rosso finché non si riesce a misurare.
