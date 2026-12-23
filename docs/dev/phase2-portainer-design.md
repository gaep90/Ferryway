# Phase 2 design – migration routes and Portainer configuration backup

This document extends `docs/dev/phase2-design.md` (the phase 2 contract, decisions P1–P34).
Where the two differ on **which nodes can migrate**, **how the stack is created on the arrival
node through Portainer** and **Git updates of a Portainer stack**, this document wins. Everything
else of that contract stays: phases A–D, holds, the final cold copy, the gates of a rollback.

It answers three owner decisions of the specification's decision log:

- 17 Dec, "Migrazione": migration also works between plain Docker nodes and between Docker and
  Portainer nodes. Between two Portainer environments Ferryway uses Portainer's own migrate
  call, to be verified first.
- 16 and 17 Dec, "Portainer": the backup of Portainer's configuration through its API is built
  in phase 2.

Evidence: `spikes/phase2/portainer/` (README, scripts, masked logs in `out/`), real runs on
Portainer CE 2.45.5 and 2.39.9 with two Docker-in-Docker nodes (Engine 28.0.4 and 29.10.0).
Scenario ids (S1, A1, B2, K3, ...) are the headings of those logs. Portainer's source and
official documentation are cited where a run cannot show a point. "Documentation" is Portainer's own
documentation repository, https://github.com/portainer/portainer-docs, branches `2.45` and `2.39`,
read on 22 Dec 2026 (docs.portainer.io refuses automated reads); "source" is
https://github.com/portainer/portainer, tags `2.45.5` and `2.39.9`.

Two builders can start from it: **builder 1** Part 1 (migration routes), **builder 2** Part 2
(configuration backup). File ownership is at the end.

---

# Part 1 – Migration routes

**Owner's answers of 22 Dec** (they replace the defaults this part was first written with):

- two environments of one Portainer: `associate` and `start` at the switch (route `portainer_move`,
  1.6), not `migrate`: one stop, nothing lost, no second stop at the confirmation;
- Git updates are suspended before the stop and put back at the end, in a migration and in the
  restore on another node; if they cannot be suspended, nothing is stopped;
- from Portainer to a Docker node the agent recreates the stack from the Docker description
  (yellow), and no Compose file is written on the node;
- two different Portainer instances: a new stack, with what is lost in a yellow row.

**Built in the central:** the gates and the choice of the route (`migration/routes.py`, tests in
`test_migration_routes.py`); the Git updates of 1.3 (`portainer/updates.py`, tests in
`test_portainer_updates.py` and `test_restore_updates.py`).

## 1.1 What Portainer's migrate call does

`POST /api/stacks/{id}/migrate` with `{EndpointID, SwarmID?, Name?}`. Portainer documents it as
"re-create the stack inside the target environment before removing the original stack" (API
description in `api/http/handler/stacks/stack_migrate.go`, tags 2.45.5 and 2.39.9), and says that
it "does not relocate the content of any persistent volumes" (documentation,
`user/docker/stacks/migrate.md`).

| Question | Answer | Evidence |
| --- | --- | --- |
| What moves | The stack's record: same id, Compose file, environment values, access rules, Git link, webhook id. Same for stacks made from text, an uploaded file or Git | S1, S7 |
| What does not | Volume data (a new empty volume is created), the containers' writable layers, anonymous volumes. External networks and local images must already be there, or it fails | S1, S2, M6 |
| Order | `compose up` on the target, then `compose down` (without volumes) on the source, then the record is saved | S1, S2, source |
| Both nodes at once | **Yes** when the source runs: 0.9 s and 4.6 s in S1 for one small container, longer with a health check or a slow stop | S1 |
| Source containers | **Deleted by the same call.** Named volumes stay | S2 |
| Source held by Ferryway (stopped, policy "no") | Never started again. Deleted all the same | S2 |
| Source stopped in Portainer | Started on the target, while the record still says "inactive" | S3 |
| Target deploy fails | HTTP 500, the record stays on the source, the source is untouched, half-made containers stay on the target; a retry gets 409 until they are removed | S4 |
| Source agent does not answer | HTTP 500 **after** the target started: a running source stack runs on **both nodes with no end**; the record still points to the source; a retry gets 409 | S5 |
| Any container of the project already on the target | 409, even a stopped one: the call cannot adopt a stack Ferryway already started there | S9 |
| Duration, lost answer | Synchronous (as long as `compose up`); it goes on when the client leaves | S6 |
| Scope | Environments of **one** Portainer only: an id the instance does not know is 404 | M4 |
| 2.39 against 2.45 | Same behaviour in every migrate scenario (S1–S9, M1–M4). 2.45 also checks the caller's rights on the target environment | logs of both, source diff |

## 1.2 The conflict with the owner's rules, and the sequence that respects them

Used **as the switch**, the call breaks two fixed rules:

- **"The old stack stays intact until the final confirmation."** The call deletes the old
  containers in the same request (S2). Migrating back creates new ones: files in the containers'
  own layer and in anonymous volumes are lost (S2b).
- **"A stack never runs on two nodes."** Kept only if Ferryway stops the source first; the call
  alone runs both (S1), and with a silent source agent it leaves both running (S5).

Used **at the final confirmation**, it breaks none. This is what is built (route
`portainer_migrate`; whole sequence in M5, on a Git stack with a webhook):

1. The switch works as today, with a second, **temporary** Portainer stack made from the file and
   values Portainer has. The old Portainer stack and its containers stay on the old node, stopped.
2. Until the confirmation, rollback and "back to the old node" work as today: nothing was moved.
3. At the confirmation Ferryway deletes the temporary stack (volumes stay) and calls `migrate`.
   Portainer starts its own stack on the new node, on the volumes with the live data, and deletes
   the old, stopped containers. The final result has the old id, Git link, webhook and access rules.

What it costs, stated plainly:

- **A second stop, at the confirmation**: 3.3 and 3.5 s for one small container (M1), otherwise as
  long as the stack's stop and start.
- The new node's containers are created again: what they wrote since the switch **in their own
  layer or in anonymous volumes is lost**; named volumes and bind folders are kept (M1).
- If that deploy fails, the stack is down on both nodes until the way back is done (M2). The way
  back is automatic: leftovers removed, the temporary stack started again on the same volumes. It
  works when the cause was Portainer's or is gone, and not while the cause is still there (M2).
- If the old node goes silent in that moment, the stack runs on the new node while Portainer's record
  still points to the old one; a new attempt costs one more stop (M3).

**A better sequence without that call exists: `associate` + `start`** (1.6). It gives the same result
at the switch itself, with no second stop and nothing lost, but it is not the call the owner
decided on, and Portainer documents it for another purpose. It is owner question 1.

## 1.3 Found on the way: Git updates restart a held stack

**A webhook or Portainer's Git polling starts the old, stopped stack again** (S8, B3). The old
containers are deleted and new ones run on the old node, with the policy of the Compose file.

- This hits the migration already built on `p2-integration`: the old Portainer record stays on
  the old environment from the switch to the confirmation. A push in that time runs the stack on
  two nodes. The remnant rule stops it again only after the next inventory.
- It also hits phase 1's restore on another node, which holds the origin the same way.
- The webhook ignores the record's status (source, `RedeployWhenChangedFromWebhook`).
- Polling skips an **inactive** record on 2.45. On 2.39 the interval belongs to the stack. Since
  2.44 it belongs to the Git *source*, shared by every stack of that repository, and an interval
  sent with a stack starts nothing (B3; `Stack.AutoUpdate.Interval` is deprecated).

So Ferryway **suspends Git updates before the stop** and puts them back where the stack ends up:

| Step | Call | Stops |
| --- | --- | --- |
| 1 | `POST /api/stacks/{id}/git` with everything as read and `AutoUpdate: null` | the webhook (404 while suspended, B2); on 2.39 also the polling |
| 2 | `PUT /api/stacks/{id}/associate?endpointId=<its own environment>&orphanedRunning=false` | polling on 2.45 (B3): the record becomes inactive, no container is touched |
| back 1 | `associate` with the environment where the stack is and `orphanedRunning=true` | – the record is active again, no container is touched (M5). Skipped when the record already has the status it had: a stack that was inactive stays so |
| back 2 | `POST /api/stacks/{id}/git` with the saved `AutoUpdate` | – same webhook id (B2, M5) |

Rules for these calls, because they rewrite what they are given:

- **Everything left out is emptied** (`stack_update_git.go`, 2.39.9 and 2.45.5): `Env`, the reference
  name, `TLSSkipVerify` and the login are sent as just read. On 2.39 also
  `RepositoryAuthorizationType`, which the spike did not send. On 2.45 `AdditionalFiles` and
  `ConfigFilePath` are left out on purpose: absent, they stay as they are.
- With polling alone on 2.45 only `associate` is called: the interval is the Git source's.
- `associate` moves the access rule **before** it checks that the environment exists
  (`stack_associate.go`), so Ferryway looks for the environment in Portainer's list first.
- Before each of these calls the record is read: its name and environment must be the stack's, and
  the node must still be linked to the instance noted when the migration was made.
- 2.45: send `SourceID` from the stack's `GitSourceId`. The repository address and login are then
  not touched. 2.39: send `RepositoryAuthentication: true`, the user name as read and an **empty
  password**: Portainer keeps the stored one (B2). With a login, Portainer 2.39 then contacts the
  Git server (source); if that does not answer, the call fails and the switch ends before anything
  is stopped.
- On 2.45 reading the stack back still shows `AutoUpdate.Interval` (filled from the source).
  Check `Webhook` empty and `Status` 2, never "`AutoUpdate` is null".
- A redeploy that Portainer started just before may still be running. After suspending, wait until
  the record is not deploying (`Status` 3, 2.45); 2.39 does not say. The final copy's check
  `STARTED_DURING_COPY` and the inventory before C4 stay the net under this.
- `AutoUpdate` holds the webhook id, which is enough to trigger a redeploy without a login: it
  is stored encrypted and never logged or shown.
- `associate` also writes the record's creation date and author (source): the author becomes the
  user of Ferryway's API key, and later webhook redeploys run with that user's rights.

**When they go back.** `updates_state` says it, and the sweep of the service (every 2 s) acts on
it, so no exit of a run has to remember it, a restart of the central included:

| State | Meaning | Left when |
| --- | --- | --- |
| `suspended` | committed, with the saved settings, before Portainer is asked anything | the run has ended and the stack is where it belongs. Not in `switching`, `rolling_back`, `rollback_failed`, `pending_confirmation`, `returning`, `cleaning` |
| `restore_pending` | to be put back; tried at once, then every 2 minutes, and by "Try again" (`portainer-retry`) | Portainer shows them as they were |
| `restored` | done; the saved value is deleted | – |
| `dropped` | the old Portainer stack was deleted, or closed without cleaning up, or somebody moved it in Portainer; the saved value is deleted | – |

- An answer that is lost, or a read that does not show the wanted state, is a failure: before the
  stop the switch ends `updates_not_suspended` and what was changed is put back.
- Right before the new stack is created the record is read once more: a redeploy that had begun
  before the suspension writes the old settings when it ends. They are suspended again, or the
  switch rolls back.
- A new run on the same stack first puts back what an earlier one still holds; if it cannot, it does
  not start. Otherwise it would save "no updates" as the state to go back to.
- **Restore on another node.** After a success the old stack stays stopped on the old node for as long
  as nobody removes it: putting the updates back would start it there. They stay `suspended` while
  that claim is open, then `dropped`. After a failure they go back; after `rollback_blocked` only
  when "start anyway" succeeded. When the old node is lost, a Portainer that does not answer
  does not stop the restore: nothing runs there to protect, and Portainer may have been on that node.

## 1.4 Route matrix

"Agent" is the Ferryway agent, "Portainer" the central's call. In **every** row the old stack is
stopped by the old node's agent (`stack.stop{RELOCATE}`, policy "no"), the data travels in the
final cold copy, and the old volumes are removed by the agent's `stack.remove` only after the
confirmation.

| From → to | Route (`recreate_route`) | Definition | Created on the arrival by | Old side after the confirmation |
| --- | --- | --- | --- | --- |
| Docker → Docker | `agent_compose`, or `agent_description` | Compose files read from the old node, saved with the copy; else the Docker description | agent `restore.stack.recreate` | agent `stack.remove` |
| Docker → Portainer | `portainer` when one self-contained Compose file; else `agent_compose` / `agent_description` (yellow) | the same, sent as text with the `.env` values | Portainer create from text; else the agent | agent `stack.remove` |
| Portainer → Docker | `agent_description` (yellow) | Docker description saved with the copy; Portainer's file stays downloadable from the stack page | agent | Portainer `DELETE`, then `stack.remove` |
| Portainer → Portainer, **same instance** | **`portainer_migrate`** (new) | Portainer's file and values; at the confirmation Portainer's own files | switch: Portainer create from text (temporary), else the agent; confirmation: Portainer `migrate` | `migrate` removes the containers, then `stack.remove` for volumes, networks and hold. **No `DELETE`** |
| Portainer → Portainer, **other instance** | `portainer`; else the agent (yellow) | file and values read from the old instance, saved with the copy | Portainer create from text on the other instance | Portainer `DELETE` on the old instance, then `stack.remove` |

- **Every old Portainer stack** has its Git updates suspended from the switch to the end.
- **Two instances:** no call moves a stack between them (M4). It becomes a new text stack: its id, Git
  link, webhook, automatic updates and access rules are lost. Yellow row
  `recreate.portainer_new_stack`.
- **Same instance, several files or `env_file`:** the temporary stack cannot be a text stack; the
  agent recreates it from the description until the confirmation (yellow, existing rule), then
  Portainer's own files are used.

Rollback before C6 is today's on every route: the arrival stop (the gate); Portainer `DELETE` of the
**created** stack when there is one; `stack.remove{key, hold}`; `stack.start{HELD}` on the old node;
then "back 1" and "back 2" of 1.3 on the old environment. "Back to the old node" ends the same way.

**Never `DELETE` a record that has moved.** For an administrator, Portainer treats a `DELETE` whose
`endpointId` is not the record's as removal of an orphan: it deletes the record and its files,
and removes the project's containers on the environment named in the call (B5). The step
`portainer` of today's cleanup (`_portainer_delete_old`), run after `migrate`, would delete the live
stack's record. Guard in one place: before any `DELETE`, read the record; its `EndpointId` must be
the one in the call.

## 1.5 The steps that change

### Switch: new step `updates`, before `stop`

For every route whose old stack is a Portainer stack with a Git link.

| What | On failure |
| --- | --- |
| Save `AutoUpdate` encrypted, **commit**, suspend (1.3), read back | put back; state `precopied`, reason `updates_not_suspended`; nothing was stopped |

`close` of the switch leaves them suspended: they go back at the end of the confirmation, of a rollback
or of a return. A put back that fails never undoes anything: `updates_state = restore_pending`,
retried every 2 minutes, yellow on the page.

### Confirmation on `portainer_migrate` (stretch `migration.cleanup`)

Steps `recheck`, `arrival_stop`, `migrate`, `health`, `remove`, `close`; both nodes locked, not only
the old one.

| Step | What | On failure |
| --- | --- | --- |
| `recheck` | both agents connected; Portainer reaches **both** environments (`GET /endpoints/{id}/docker/info`); the record is on the old environment; the old stack is held and stopped; images and external networks are on the new node (a missing one makes `migrate` fail, M6) | nothing was stopped: the stretch waits (existing `waiting_portainer`) or ends, state `pending_confirmation` |
| `arrival_stop` | agent `stack.stop{RELOCATE}`, Portainer `DELETE` of the temporary stack, `stack.remove{key, hold}` without volumes. `migrate` refuses while any container of the project is there (S9) | way back |
| `migrate` | store the time sent, `POST /stacks/{id}/migrate`, read timeout `portainer_deploy_wait(health)` | see below |
| `health` | agent `stack.start{CHECK}` | way back (the old containers are already gone here, the old volumes are not) |
| `remove` | link the stack to its old Portainer id, then `stack.remove{key, hold: C1's stop, volumes, networks}` on the old node. **Only here the old data goes** | as today: retry the cleanup |
| `close` | "back 1", "back 2" of 1.3 on the new environment | `restore_pending` |

The answer to `migrate`:

| Answer | Record | Meaning, action |
| --- | --- | --- |
| 200 | new environment | done |
| lost (timeout, central restarted) | new environment | done: the call goes on without the client (S6) |
| lost | old environment | still running or failed: wait `portainer_deploy_wait`, then as the next two rows by what runs |
| 500 | old, no healthy container on the new node | the deploy failed (S4, M2): **way back** |
| 500 | old, containers healthy on the new node | the old node went silent (M3): leave the stack running there; state `cleaning`, reason `portainer_record_pending`, "Retry the cleanup" explains that it stops the stack once more |
| 409 | old | leftovers or another stack of that name: way back |

**Way back** (M2, M3): remove the leftovers of the project on the new node (never its volumes), create
the temporary stack again, `stack.start{CHECK}`. State `pending_confirmation`, reason
`portainer_migrate_failed`, high alert. When that fails too, the stack is down: critical alert
`stack_not_restarted`, state `cleaning`, "Try again". The old volumes are still there but older than
the switch: the old node is **not** started by itself.

The confirmation dialog says it before the name and the code are asked: the stack stops once more,
and what its containers wrote outside volumes since the switch is lost.

**Portainer matching** (`PortainerSync._apply_stacks`, every five minutes) must skip stacks with a
migration in `switching`, `rolling_back`, `rollback_failed`, `returning`, `cleaning`: between the
steps the record and the containers do not agree, and it would unlink the stack.

## 1.6 The alternative: `associate` + `start` at the switch

Not built unless the owner chooses it (question 1). Everything in 1.3, 1.4 (other rows) and the data
model is the same for both, so the choice can wait until `portainer_migrate` is started.

1. `PUT /api/stacks/{id}/associate?endpointId=<new>&orphanedRunning=false` moves the record and
   its access rules to the new environment and marks it inactive. It touches no container (A1).
2. `POST /api/stacks/{id}/start?endpointId=<new>` runs `compose up` there from Portainer's files.

| | `migrate` at the confirmation | `associate` + `start` at the switch |
| --- | --- | --- |
| Stops of the stack | two | one |
| Containers' own layer and anonymous volumes on the new node | lost at the confirmation (M1) | kept |
| Old containers until the confirmation | intact (M1, M5) | intact (A1, B1) |
| Rollback | today's; nothing moved | `associate` back, the same old containers start (A2, B1) |
| Old node's Portainer Agent silent | the confirmation waits; in the worst moment M3 | not needed (B1) |
| Several files, `env_file` | description until the confirmation | Portainer's files at once (B4) |
| Failure window | after the user confirmed | inside the switch, with the existing rollback |
| Documented by Portainer for this | yes | no: "Associate an orphaned stack to a new environment" (administrator only). It accepts a stack that is not orphaned on 2.39.9 and 2.45.5 |

If it is chosen, `recreate_route = portainer_move`, C4 is `associate` + `start`, the confirmation has
nothing to do in Portainer, and these findings apply:

- `start` is synchronous and **writes the record when it ends, over any `associate` made meanwhile**
  (A4): never associate back before it has settled (`Status` 1 started, 4 failed; `Status` 2 with no
  answer: wait, then `portainer_deploy_unknown`).
- After a failed `start` (A3): 2.45 sets `Status` 4 and refuses another one (409) until `associate`
  resets the record; 2.39 leaves `Status` 2. On both the half-made containers must go first.
- No `DELETE` on any path (B5).

## 1.7 What exists and what changes

Already there and unchanged: the state machine, all seven agent types, `restore.stack.recreate`
from Compose files and from the description, the create route with its deploy wait, checks,
retention, recovery hold. `agent/` and the protocol need **no change**: a Docker node runs the
operations a Portainer node runs, and Docker → Docker is the agent route that already exists as
the fallback (read in the code; proof R1 has to show it).

What keeps migration to Portainer nodes today is only the gates in
`central/src/ferryway_central/migration/service.py`.

| File | Change |
| --- | --- |
| `migration/service.py` `_node_problem`, `_migratable`, `targets` | drop `no_portainer` as a refusal. `portainer_down` only when this migration needs that instance: the old stack is a Portainer stack, or the route creates through it |
| `migration/service.py` `_route` | today it answers `portainer` whenever the definition allows it, **without looking at the arrival node**. New order: `portainer_migrate` when the stack is a Portainer stack, both nodes are matched to the same instance and the version is supported; `portainer` when the arrival node is matched and the definition allows it; else the agent. Kept in a pure function `migration/routes.py: choose(...)`, which also says how the temporary stack is made |
| `migration/portainer_steps.py` (new) | suspend, put back, the confirmation of 1.5 and its way back; `service.py` only calls it (it has 4,655 lines already) |
| `migration/service.py` `_portainer_delete_old`, `_delete_arrival_portainer`, rollback's `DELETE` | the `EndpointId` guard of 1.4 |
| `migration/model.py`, `checks.py`, `plan.py` | steps, reasons, rows and flags below. `updates` is cancellable |
| `portainer/client.py` | `GitSourceId` and `AutoUpdate` of a stack (`repr=False`), `migrate_stack` (own timeout), `associate_stack`, `update_git`, `environment_answers` |
| `portainer/sync.py` | the skip of 1.5 |
| `restores/service.py` | the same suspend and put back around an origin held by a restore on another node (1.3) |
| `db/` | revision 0014 (below) |
| `web/` | texts and rows below; route name; the updates notice; the confirmation dialog |
| `docs/manual/migration.md`, `nodes.md` | "Migration works between nodes that are both in a registered Portainer" is no longer true; the second stop |

### Data model (revision 0014, `stack_migrations`)

| Column | Type | Use |
| --- | --- | --- |
| `origin_auto_update` | LargeBinary, null | the saved `AutoUpdate`, sealed (`crypto.seal`); cleared once put back or at the end |
| `updates_state` | String(16), null | `suspended`, `restored`, `restore_pending`, `dropped` (create route after the confirmation) |

`recreate_route` is a String(32) and takes the new value `portainer_migrate` without a schema
change; the time `migrate` was sent and the way back live in the `result` bag. For a held restore
the same two columns are added to `restores`.

### API

- `GET /migrations/targets`: `migratable.reason` and `targets[].reason` lose `no_portainer`, gain
  `portainer_down`; `targets[].portainer` stays null for a Docker node; new `targets[].route`
  (best guess: `portainer_migrate`, `portainer`, `agent`).
- `MigrationDetail.route`: new value `portainer_migrate`; new
  `updates: {state, kinds: ["webhook" | "polling"]} | null`.
- Failure reasons: `updates_not_suspended`, `portainer_migrate_failed`, `portainer_record_pending`.
  No new endpoint: `confirm` and `retry-cleanup` run the new steps, `portainer-retry` also retries a
  pending put back.

### Check rows

| Row | Level | When |
| --- | --- | --- |
| `nodes.portainer_down` | red | an instance this migration needs does not answer |
| `recreate.portainer_migrate` | yellow | at the confirmation Portainer moves its own stack (id, Git link, webhook, access rules): one more stop, and data outside volumes written since the switch is lost |
| `recreate.portainer_new_stack` | yellow | it becomes a new Portainer stack; `items`: what is lost (`git`, `webhook`, `updates`, `access`) |
| `recreate.leaves_portainer` | yellow | a Portainer stack goes to a Docker node: Ferryway, not Portainer, manages it there |
| `recreate.updates_suspended` | green | Git updates pause from the switch until the stack is settled |
| `recreate.agent_route` | yellow | unchanged, but **not** for a Docker arrival node, where the agent is the normal way (green `recreate.agent`) |

### Texts (en / it)

| Key | English | Italian |
| --- | --- | --- |
| `migration.checks.recreate.portainer_migrate` | When you confirm, Portainer moves its own stack to the new environment, with its Git link, webhook and access rules. The stack stops once more, and what its containers wrote outside volumes since the switch is lost. | Alla conferma Portainer sposta il proprio stack nel nuovo ambiente, con collegamento Git, webhook e regole di accesso. Lo stack si ferma un'altra volta, e si perde ciò che i container hanno scritto fuori dai volumi dopo il passaggio. |
| `migration.checks.recreate.portainer_new_stack` | Portainer will create a new stack. These are lost: {items}. | Portainer creerà un nuovo stack. Si perdono: {items}. |
| `migration.checks.recreate.leaves_portainer` | The new node is not in Portainer: Ferryway recreates the stack there and Portainer no longer manages it. | Il nuovo nodo non è in Portainer: Ferryway ricrea lì lo stack e Portainer non lo gestisce più. |
| `migration.checks.recreate.updates_suspended` | Automatic Git updates pause during the switch, so Portainer cannot start the old stack again. | Gli aggiornamenti automatici da Git si fermano durante il passaggio, così Portainer non può riaccendere il vecchio stack. |
| `migration.checks.recreate.agent` | The Ferryway agent recreates the stack on the new node. | L'agente di Ferryway ricrea lo stack sul nuovo nodo. |
| `migration.steps.updates` | Pause Git updates | Ferma gli aggiornamenti da Git |
| `migration.updates.pending` | Git updates are still paused: Portainer did not answer. Ferryway tries again every 2 minutes. | Gli aggiornamenti da Git sono ancora fermi: Portainer non risponde. Ferryway riprova ogni 2 minuti. |
| `migration.failures.updates_not_suspended` | Portainer did not pause the Git updates of this stack. Nothing was stopped. | Portainer non ha fermato gli aggiornamenti da Git di questo stack. Nulla è stato fermato. |
| `migration.failures.portainer_migrate_failed` | Portainer could not move its stack. The stack runs on the new node as before; the old one is untouched. Confirm again later. | Portainer non è riuscito a spostare il suo stack. Lo stack gira sul nuovo nodo come prima; quello vecchio è intatto. Conferma di nuovo più tardi. |
| `migration.failures.portainer_record_pending` | The stack runs on the new node, but Portainer still lists it on the old one. A new attempt stops it once more. | Lo stack gira sul nuovo nodo, ma Portainer lo elenca ancora sul vecchio. Un nuovo tentativo lo ferma un'altra volta. |
| `migration.confirm.secondStop` | The stack stops once more while Portainer moves it. | Lo stack si ferma un'altra volta mentre Portainer lo sposta. |

`no_portainer` texts are removed from both catalogs. A stack recreated on a Docker node keeps the
labels Portainer's Compose gave it, so the stack page's `portainer_hint` ("looks like a Portainer
stack, but no registered instance matches it") would be wrong there: hide it when the stack's
last node change is a migration.

## 1.8 Tests

Unit (`central/tests/`, with `fake_portainer.py` extended by `migrate`, `associate`, `git`, a
`Status`, and a `migrate` that ends late):

- `test_migration_routes.py`: `choose` for the matrix, Portainer down on each side, unsupported
  version, two instances.
- `test_migration_portainer_confirm.py`: happy path; every row of the answer table; the way back, and
  the way back failing; central restart at each step; nothing stopped when `recheck` fails; old
  volumes removed only after `health`; **no `DELETE` whose environment is not the record's** (the
  fake fails the test on one); the matching run in `cleaning` leaves the stack linked.
- `test_portainer_updates.py`: both API shapes (`GitSourceId` present or not), environment values
  sent back whole, saved value sealed and cleared, webhook id absent from logs, audit, errors.
- `test_migration_revision.py`: 0014 up and down on SQLite and PostgreSQL.

End to end (`tests/e2e/migration.py`, both Portainer lines through `FW_PORTAINER_VERSION`):

| Proof | What |
| --- | --- |
| R1 | Docker → Docker: a two-file Compose stack with `.env`; identical data; confirm; clean |
| R2 | Docker → Portainer: appears as a Portainer stack, runs, old files kept on the old node |
| R3 | Portainer → Docker, and "back to the old node" from there |
| R4 | same instance: a Git stack with a webhook. **A push and a webhook call between the stop and C6, and again before the confirmation: no start event on the old node**, old container ids unchanged. After the confirmation: same Portainer id, Git link and webhook on the new environment, record active, data written on the new node before the confirmation still there, a push redeploys on the new node only |
| R5 | R4 with a failing health check in the switch (the same old containers run again and the webhook works there), and a `migrate` that fails at the confirmation (a port taken in between): the way back brings the stack up on the new node, old volumes untouched, a second confirmation succeeds |
| R6 | two instances (a second Portainer CE in node F's engine): new stack there, old record deleted only after the confirmation |

R4 needs a small Git server in the test network: `spikes/phase2/portainer/gitserver.sh` shows one.
Its stack must use an image that a registry in reach serves: Portainer's Git redeploy always pulls,
and with a local-only image it fails before starting anything, so the proof would pass for the
wrong reason (it did once in the spike). Include the control: without the suspension the same push
does start the old stack.

---

# Part 2 – Backup of Portainer's configuration

## 2.1 What the API does

`POST /api/backup` with `{"Password": ""}` answers with the archive. `POST /api/restore` takes it
back as a form (`file`, `password`).

| Question | Answer | Evidence |
| --- | --- | --- |
| Contents | A `tar.gz` of the database (`portainer.db`, and the whole database again as `export-<time>.json`), `portainer.key`/`.pub`, `certs/`, `chisel/`, `compose/<stack>/` (files and `stack.env`) and, when present, `tls`, `custom_templates`, `edge_stacks`, `edge_jobs`, `extensions`, `config.json`: users, API keys, access rules, environments, stacks. **No containers, no volumes** | K1, source `api/backup/backup.go`, FAQ "What does Portainer's backup include?" |
| Secrets | Without a password, the environment values of the stacks are in it **in clear** | K1 |
| Encryption | With a password the whole file is encrypted (header `AES256-GCM`; key by Argon2id) | K1, source `api/crypto/aes.go` |
| Rights | Administrator only, an administrator's API key is enough. A normal user gets 401, and so does a call with no login. A JSON body is required (`{}` at least) | K2 |
| Size and time | About 19 kB and under 0.4 s with three small stacks (up to 2.3 s under load, K3). Git stacks add a clone of their repository each: it can become large | K1, FAQ "Why is my Portainer backup so large?" |
| Effect on a running Portainer | No container touched. Every other call that writes waits while the backup runs, up to 1 minute, then 408. **2.39 closes its database during the copy**: reads with a valid key can get 401 or 500 for a moment (18 of 2,253 reads during 13 backups; none without a backup). 2.45 copies it open: no read failed | K3, `reads.py`, source `api/datastore/backup.go`, `offlinegate.go`, `server.go` |
| **During a deployment** | **The backup waits for every running write call to end, and new ones queue behind it**: with a 12 s health check, the backup took 16.6 s and a small unrelated write 15.5 s, on both versions | K4 |
| **Is a 200 proof of a good archive?** | **No.** Portainer names its work folder by the second and deletes it after the answer: of 40 backups sent one right after the other to 2.45.5, 3 answered 200 **without `portainer.db`** and 2 failed; 1.1 s apart all 40 were whole. Such an archive restores to an empty Portainer with no error (this is how it was found). Not seen on 2.39.9, whose code names the folder the same way | `rapid.py`, source `api/backup/backup.go` |
| On Portainer's volume | While it runs, a clear copy is under `/data/backup`; afterwards no file is left | K1, source |
| Restore conditions | Only an instance **without an administrator**: 400 otherwise. The setup token of its log is needed (403 without it; since 2.39.4 and 2.43). Portainer locks itself 5 minutes after its first start if nothing was set up. Wrong password: 500, nothing changed | K5, FAQ "setup token" |
| After a restore | Portainer loads it by itself within a second, the container keeps running. Same users, API keys, certificate and agent keys: environments and Ferryway's saved key work at once | K5 |
| Version | An archive goes into the same version or a newer one. 2.45.5 into 2.39.9: Portainer accepts it, then **does not start any more** ("database schema version does not align"). 2.39.9 into 2.45.5 works | K6 |
| CE against Business | CE: this call and the download only. Scheduled local backup, S3 and Azure are Business features, so CE has no schedule of its own | documentation, `admin/settings/general.md` |
| 2.39 against 2.45 | Same call, contents, encryption and conditions; the closed database above is 2.39 only. 2.45 adds clearer errors in FIPS mode | logs of both, source diff |

Consequences for Ferryway: run it at a quiet hour; read timeout 10 minutes (a deployment may be
running); never at the same time as Ferryway's own Portainer calls (PB6). A wait that already
started inside Portainer cannot be cancelled from outside.

## 2.2 What is built

Every registered Portainer instance gets its configuration saved on a schedule, encrypted twice:
by Portainer with a password Ferryway derives, then by restic on every enabled primary
destination.

```text
central -- POST /api/backup {password} --> Portainer
central <-- encrypted archive ------------ Portainer     (opened in memory only to check it)
central -- restic (backup --stdin) ------> <root>/portainer/<instance-id>/  on each destination
```

It works beside the copy of Portainer's own volume as a stack, and does not replace it: the API
copy needs no stop and can be loaded into a new instance; the volume copy also holds what the
archive leaves out.

### Decisions

- **PB1 One repository per instance and destination**, `<root>/portainer/<instance-id>`, next to
  `catalog/` and `repos/`. No agent can read it: the node route serves `<root>/repos` only
  (`destinations/supervisor.py`) and asks for a grant on a row of `repositories`
  (`destinations/authz.py`), which this repository does not have. The
  recovery comparison lists `repos/` only, so it is not reported as an unknown repository.
- **PB2 restic password:** `repository_password(instance_id)`, the existing label
  `ferryway/v1/repo-password/<uuid>` with the instance's id. Ids are UUIDv7 and never shared with
  a repository. The offline tool opens it with no change.
- **PB3 Archive password:** derived too, never stored: HKDF label
  `ferryway/v1/portainer-backup/<instance-id>`, base64url without padding. New:
  `KeySet.portainer_backup_password(id)`, `ferryway-recover portainer-backup-password --instance
  <uuid>`, and vectors in `testdata/key-derivation-vectors.json`. Always sent: an archive without
  it carries every stack's environment values in clear (K1), and a Portainer in FIPS mode
  refuses one without a password (2.45 source).
- **PB4 The central writes it, like the catalog copy** (`recovery/copier.py`): restic runs on the
  central, no agent and no grant is involved.
- **PB5 The archive is spooled, not held in memory**, in `<data_dir>/spool/` (0700, file 0600,
  already encrypted by Portainer), deleted at the end and swept at start. It is written to restic
  only after the whole body arrived: a cut `--stdin` stream would leave a valid snapshot of a
  truncated file (spike M4). Limit 2 GiB.
- **PB6 One Portainer write at a time per instance:** `PortainerSync.write_lock(instance_id)`,
  taken by this backup (at least 2 seconds after the previous one) and by every create, start,
  associate, delete and agent installation of Ferryway. See "During a deployment" in 2.1.
  - The lock covers Ferryway's **reads** of that instance too: on 2.39 a read during the backup can
    get 401 (which `client.py` reports as `key_refused`) or 500. Such an answer that arrives while a backup of that
    instance runs is asked again afterwards, never recorded or alerted.
  - **It never makes a migration wait.** A backup can sit up to 10 minutes inside Portainer behind
    somebody's deployment. It does not start while a stretch of a migration, or a restore on another
    node, that uses the instance is open: it is put off, and tried again when that ends. A stretch
    that finds a backup running waits for it **before** its first stop, never after.
- **PB7 Nothing is written while the central is held after a recovery**, as for catalog copies: the
  old central may prune the same repository.
- **PB8 Every archive is opened and checked before it counts as a copy**, because a 200 is not
  proof (2.1). `portainer/archive.py` decrypts it block by block in memory, never to disk, reads
  the tar to its end and requires a non-empty `portainer.db` (or `portainer.edb`) and
  `portainer.key`; else `archive_incomplete`, one more try after 5 seconds, then the alert. The
  format and a proven reader with the central's own `cryptography` 51.0.1 are in
  `spikes/phase2/portainer/open_archive.py` (from Portainer's source, both lines). A header
  `FIPS-AES256-GCM` or any other: `archive_unknown_format`, the copy is kept and shown as "not
  checked". Names only are read; nothing of the content is logged.

### Schedule, retention, manual run

- On by default for every instance, **every day at 04:00** in the installation time zone; time,
  days and on/off per instance. `schedule/times.py` computes the times.
- A run missed while the central was off **runs at start** when the last good copy is older than
  the last due time. Unlike a round it stops nothing.
- A failed destination is retried after 15 minutes, then every hour until the next run. The
  archive is asked for again, not kept.
- Retention: the installation's default counts at creation (7 daily, 4 weekly, 6 monthly), per
  instance, computed by `retention.plan_retention`; the newest good copy always stays. Forgets
  name explicit snapshot ids, then prune. Two encrypted archives of the same state share nothing (K1):
  the space is copies × size.
- "Back up now" for administrators.
- A weekly check of each repository in the maintenance window, beside the catalog's
  (`maintenance/service.py`, job kind `portainer`).

### Failure alert

New event `portainer_backup_failed`: high, lasting. Key `portainer:<instance>:<destination>`, or
`portainer:<instance>` when no archive arrived. Raised at the first failure, closed by the next
good copy, by switching the backup off, or by deleting the instance. Codes: `key_refused`,
`unreachable`, `timeout`, `certificate_changed`, `archive_incomplete`, `archive_unknown_format`,
`archive_too_large`, `destination_unreachable`, `repository_missing`, `repository_locked`,
`master_key_wrong`, `backup_failed`.

### Data model (revision 0014)

`portainer_backup_settings`: `instance_id` (PK, FK `portainer_instances`, cascade), `enabled`,
`at` String(5), `weekdays` JSON, `keep` JSON, `next_run_at`, `updated_at`.

`portainer_backups`, one row per snapshot: `id`; `instance_id` (plain column: copies outlive the
instance), `instance_name`, `portainer_version`; `destination_id` (FK, cascade), `snapshot_id`,
`size_bytes`, `sha256`; `run_id`; `trigger` (`schedule`, `late`, `manual`); `status` (`ok`,
`unchecked`, `failed`, `forgotten`), `failure_code`; `created_at`, `forgotten_at`.

Both are exported with the catalog. Neither holds a password. A run is an `operations` row of type
`portainer.backup` with no node, like the stage 9 jobs, so Activity shows it.

### API (`/api/v1/portainer-instances/{id}`)

| Method and path | Role | Body | Answer, errors |
| --- | --- | --- | --- |
| `GET /backups` | all | – | `{settings, next_run_at, running, targets: [{destination_id, name, last_success_at, failure_code}], copies: [{run_id, created_at, portainer_version, size_bytes, sha256, destinations: [...], moved_since: [stack name]}]}` |
| `PUT /backup-settings` | admin, step-up | `{enabled, at, weekdays, keep}` | settings; 422 |
| `POST /backups` | admin | – | 202 `{operation_id}`; `recovery_hold`, `backup_running`, `no_destination` |
| `POST /backups/{run_id}/download` | admin, step-up | – | the archive **as Portainer encrypted it**; `copy_not_found`, `destination_unreachable` |
| `POST /backups/{run_id}/password` | admin, step-up | – | `{password}`, `Cache-Control: no-store` |

Download and password are two calls with two codes and two audit entries: a stolen file is
useless without the second. Audit actions: `portainer_backup.settings`, `.run`, `.download`,
`.password`, `.failed`; `.run` and `.failed` join `NOT_CONFIG_PREFIXES` of the catalog copier.

### Web

Settings → Portainer: a block "Configuration backup" on each instance (new component
`web/src/components/settings/PortainerBackups.vue`): state per destination, next run, settings,
"Back up now", the copies, and "Restore…". Copies of deleted instances are listed under "Removed
instances".

| Key | English | Italian |
| --- | --- | --- |
| `portainer.backup.title` | Configuration backup | Backup della configurazione |
| `portainer.backup.intro` | Users, access rules, environments, stack files and their variables as Portainer keeps them. Not the containers or their data. | Utenti, regole di accesso, ambienti, file degli stack e variabili, come li tiene Portainer. Non i container né i loro dati. |
| `portainer.backup.now` | Back up now | Fai il backup ora |
| `portainer.backup.restore` | Restore… | Ripristina… |
| `portainer.backup.movedSince` | Older than the move of {stacks}: Portainer would look for them on the old node. | Precedente allo spostamento di {stacks}: Portainer li cercherebbe sul vecchio nodo. |
| `alerts.events.portainer_backup_failed.title` | The configuration backup of Portainer {portainer} failed | Il backup della configurazione di Portainer {portainer} non è riuscito |
| `alerts.events.portainer_backup_failed.resolved` | The configuration of Portainer {portainer} is backed up again | La configurazione di Portainer {portainer} è di nuovo salvata |

## 2.3 How the user restores it

Portainer accepts an archive only on an instance with no administrator yet (2.1), so Ferryway
guides and does not do it. The "Restore…" page shows:

1. **Switch the old Portainer off for good.** Two instances with one configuration both drive the
   same nodes, and both run the Git updates.
2. Download the archive; show its password.
3. Start a new Portainer, **the same version as the copy or a newer supported one**, on an empty
   data volume, with the same name and ports.
4. On its first page choose "Restore Portainer from backup": the file, the password, and the setup
   token from its log (`docker logs <container>`, line `setup_token=`), **within five minutes**.
5. Portainer loads the copy by itself; sign in with the old users.
6. "Test" on the instance in Ferryway: the API key is in the archive, so the saved one works
   again.

**An old archive can break the "one node" rule.** Portainer comes back with the stacks where they
were at that time: for a stack moved since, its record points to the old node, and a Git update or
a "Start" there would run it twice. So each copy lists the stacks migrated after it
(`moved_since`, from `stack_node_history`), step 2 asks to confirm them, and after the restore the
matching run raises a yellow notice on every stack whose Portainer record sits on another node
than the stack's own.

Without the central: `ferryway-recover repo-password --repository <instance-id>` opens
`portainer/<instance-id>` with plain restic, and `ferryway-recover portainer-backup-password
--instance <instance-id>` gives the archive's password. To add to `docs/manual/recovery.md`.

## 2.4 Tests

- Unit: `test_portainer_backup.py` (schedule, late run, retry, retention, hold, lock, cut body, an
  archive without the database, unknown header, wrong password, one destination down,
  alert opened and closed, put off during a migration, `moved_since`);
  `test_portainer_backup_api.py` (roles, step-up per call, no secret in answers, audit or logs);
  key vectors in Python and Go; revision 0014 on both databases; catalog export.
- End to end (`tests/e2e/portainer_backup.py`, both lines): PC1 a scheduled and a manual copy; a
  known environment value is in no file of the destination, of `data/` or of the logs; PC2 download,
  password, restore into an empty Portainer of the same line: the stack, its value, the user and
  Ferryway's API key are back; PC3 Portainer off: alert, then resolved; PC4 the offline tool opens
  the archive without the central.

---

# File ownership and order

**Step 0, builder 1, one small commit before the two start:** revision
`0014_portainer_routes_backup.py` with the columns of 1.7 and the tables of 2.2, their models
(`db/models_migration.py`, `db/models_restore.py`, new `db/models_portainer_backup.py`), and
`PortainerSync.write_lock`. No other branch has a revision after 0013 (checked 22 Dec).

| Builder 1 – routes | Builder 2 – configuration backup |
| --- | --- |
| `migration/*`, `restores/service.py`, `portainer/sync.py`, `api/migrations.py` | new `portainer/backup.py` (service, loop), `api/portainer_backups.py`, `app.py` and `runtime.py` wiring |
| `portainer/client.py`: stack calls | `portainer/client.py`: only a new `download_backup` at the end of the class |
| `central/tests/fake_portainer.py`: stack part | its `/api/backup` part |
| | `recovery/locations.py`, `recovery/restic.py` (`backup_file`), `security/keys.py`, `tools/recover/`, `testdata/`, `maintenance/service.py`, `maintenance/restic.py`, `notify/*`, `alerts.py` |
| `web/src/lib/migrations.ts`, `components/migration/*`, `views/Migration*` | `components/settings/Portainer*`, `api/endpoints.ts`, `api/types.ts`, `lib/activity.ts` |
| `i18n/locales/*`: namespace `migration` | namespaces `portainer`, `alerts`, `activity` |
| `tests/e2e/migration.py`, `fwportainer.py` | `tests/e2e/portainer_backup.py`; asks for changes in `fwportainer.py` |
| `docs/manual/migration.md`, `nodes.md` | `docs/manual/recovery.md`, `alerts.md`, `docs/security.md` |

Merge order: step 0, builder 1, builder 2. The decision of 17 Dec that "back to the old node" brings
the new data back is **not** designed here: it changes the return of the contract (P13), and its
builder must keep the suspension of 1.3 and the matrix of 1.4.

---

# Owner questions (defaults adopted)

1. **Quando usare la chiamata di migrazione di Portainer.** Avvia il nuovo stack e cancella subito i
   vecchi container: usata al passaggio contrasta con «il vecchio stack resta intatto fino alla
   conferma». Default: si usa **alla conferma finale** (fino ad allora c'è uno stack provvisorio).
   Rispetta tutte le regole, ma lo stack si ferma una seconda volta e ciò che i container hanno
   scritto fuori dai volumi dopo il passaggio si perde. **Alternativa consigliata:** altre due
   chiamate di Portainer, `associate` e `start`, già al passaggio: stesso risultato (stesso stack,
   Git, webhook, permessi), un solo fermo, nulla perso. Funziona su 2.39.9 e 2.45.5, ma Portainer
   documenta `associate` per gli stack «orfani»: va riprovata a ogni nuova versione. Passo
   all'alternativa, sì o no?
2. **Aggiornamenti automatici da Git durante la migrazione.** Un webhook o il controllo periodico
   di Portainer riaccende il vecchio stack fermo (provato). Default: Ferryway li sospende prima del
   fermo e li rimette alla fine; se Portainer non li sospende, il passaggio non parte.
3. **Stesso problema nel ripristino su un altro nodo (fase 1).** Default: stessa sospensione anche
   lì, in questo lavoro.
4. **Da Portainer a un nodo Docker.** Default: l'agente ricrea lo stack dalla descrizione di Docker
   (giallo da accettare); il file Compose resta scaricabile da Ferryway. Alternativa: scrivere
   file Compose e `.env` (con le password in chiaro) in una cartella del nodo.
5. **Tra due Portainer diversi** nessuna chiamata sposta lo stack: si perdono collegamento Git,
   webhook, aggiornamenti automatici e permessi. Default: giallo da accettare con l'elenco.
6. **Alla conferma Portainer non riesce a spostare lo stack.** Default: Ferryway rimette da solo lo
   stack provvisorio sul nuovo nodo e avvisa; il vecchio resta intatto e la conferma si ripete. Se
   neanche quello parte: avviso critico, e il vecchio nodo non riparte da solo (i suoi dati sono
   fermi al passaggio).
7. **Backup della configurazione di Portainer: attivo da solo?** Default: sì per ogni istanza, ogni
   giorno alle 04:00, su tutte le destinazioni attive, conservazione 7 giorni, 4 settimane, 6 mesi.
   Un orario perso si recupera all'avvio del centrale (non ferma nulla).
8. **Password dell'archivio.** Default: ricavata dalla chiave madre, mai salvata; si vede con il
   codice 2FA, separata dallo scaricamento (due codici). Alternativa: una password scelta da te.
9. **Ripristino di Portainer.** Default: Ferryway guida e dà file e password, il caricamento lo fai
   tu nella prima pagina del Portainer nuovo. Alternativa: lo carica Ferryway, con indirizzo e
   token di avvio.
10. **Gravità dell'avviso `portainer_backup_failed`.** Default: alta, come il backup di uno stack.
11. **Eliminando l'istanza o la destinazione.** Default: le copie sulla destinazione non si toccano;
    quelle di un'istanza tolta restano in elenco, quelle di una destinazione tolta spariscono solo
    dall'elenco di Ferryway.
