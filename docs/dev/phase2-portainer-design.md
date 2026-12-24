# Phase 2 design – migration routes and Portainer configuration backup

This document extends `docs/dev/phase2-design.md` (the phase 2 contract, decisions P1–P34).
Where the two differ on **which nodes can migrate**, **how the stack is created on the arrival
node through Portainer** and **Git updates of a Portainer stack**, this document wins. Everything
else of that contract stays: phases A–D, holds, the final cold copy, the gates of a rollback.

It answers three owner decisions of the specification's decision log:

- 17 Dec, "Migrazione": migration also works between plain Docker nodes and between Docker and
  Portainer nodes. Between two Portainer environments Ferryway was to use Portainer's own migrate
  call, "to be verified first"; after the runs the owner chose `associate` + `start` (22 Dec).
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
`test_portainer_updates.py` and `test_restore_updates.py`); the route `portainer_move` of 1.6
(`migration/move.py`, tests in `test_migration_move.py`). **Proven end to end** on a real
Portainer 2.45.5 and 2.39.9 (`tests/e2e/routes.py`, 1.8).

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

## 1.2 Why the migrate call is not used

As the switch, it deletes the old containers in the same request (S2), against "the old stack stays
intact until the final confirmation", and with a silent source agent it leaves the stack running on
both nodes (S5). At the confirmation it respects both rules, but costs a second stop, loses what the
new containers wrote outside volumes since the switch (M1), and leaves the stack down on both nodes
when that deploy fails (M2). `associate` + `start` (1.6) gives the same result at the switch, with one
stop and nothing lost: the owner chose it on 22 Dec. The runs M1-M6 stay in the spike as evidence.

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
  switch (or the restore) goes back. A Portainer that is silent at that point is asked for 3 minutes;
  no answer is not a yes, and the switch goes back too (`portainer_unavailable`).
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
| Portainer → Portainer, **same instance** | **`portainer_move`** (new) | Portainer's own files and values, whatever their number | Portainer `associate` + `start` | agent `stack.remove`. **No `DELETE`** |
| Portainer → Portainer, **other instance** | `portainer`; else the agent (yellow) | file and values read from the old instance, saved with the copy | Portainer create from text on the other instance | Portainer `DELETE` on the old instance, then `stack.remove` |

- **Every old Portainer stack** has its Git updates suspended from the switch to the end (1.3).
- **Two instances:** no call moves a stack between them (M4). It becomes a new text stack: its id, Git
  link, webhook, automatic updates and access rules are lost. Yellow row
  `recreate.portainer_new_stack`.
- **Same instance, a Portainer version not checked** (not 2.39 or 2.45): a new stack, as between two
  instances: the calls of the move were observed on those lines only.

Rollback before C6 is today's on every route: the arrival stop (the gate); Portainer `DELETE` of the
**created** stack when there is one; `stack.remove{key, hold}`; `stack.start{HELD}` on the old node;
then "back 1" and "back 2" of 1.3 on the old environment. "Back to the old node" ends the same way.
On `portainer_move` nothing was created in Portainer: instead of the `DELETE`, the record goes back
to the old environment before the old node starts (1.6).

**Never `DELETE` a record that has moved.** For an administrator, Portainer treats a `DELETE` whose
`endpointId` is not the record's as removal of an orphan: it deletes the record and its files,
and removes the project's containers on the environment named in the call (B5). The step
`portainer` of the cleanup (`_portainer_delete_old`) does nothing on `portainer_move`. Everywhere else
the guard is in one place (`arrival.delete_stack`): before any `DELETE` the record is read; its name
and its `EndpointId` must be those of the call.

**From the Docker description no Compose runs on the arrival node**, so the pre-copy makes the
project's own networks too (with their Compose labels), not only the external ones: without them the
recreate fails with `network_missing` (found by R3). Their subnet is asked for again only when a
container has a fixed address in it or the user chose it. A subnet from Docker's own pools
(172.16.0.0/12 in /16, 192.168.0.0/16 in /20) is left to Docker: on another node it is often another
network's. The restore on another node follows the same rule.

## 1.5 The steps that change

### Switch: new step `updates`, before `stop`

For every route whose old stack is a Portainer stack with a Git link.

| What | On failure |
| --- | --- |
| Save `AutoUpdate` encrypted, **commit**, suspend (1.3), read back | put back; state `precopied`, reason `updates_not_suspended`; nothing was stopped |

`close` of the switch leaves them suspended: they go back at the end of the confirmation, of a rollback
or of a return. A put back that fails never undoes anything: `updates_state = restore_pending`,
retried every 2 minutes, yellow on the page.

**Portainer matching** (`PortainerSync._apply_stacks`, every five minutes) skips a stack whose record
a `portainer_move` has suspended or still has to put right: until then the record and the containers do
not agree, and it would unlink the stack.

## 1.6 Route `portainer_move`: `associate` + `start` at the switch

1. `PUT /api/stacks/{id}/associate?endpointId=<new>&orphanedRunning=false` moves the record and
   its access rules to the new environment and marks it inactive. It touches no container (A1).
2. `POST /api/stacks/{id}/start?endpointId=<new>` runs `compose up` there from Portainer's files
   (B4: several files and `env_file` too).

Portainer documents `associate` for "an orphaned stack" (administrator only). It accepts a stack that
is not orphaned on 2.39.9 and 2.45.5: **to be tried again on every new version** before that is added
to `SUPPORTED_VERSIONS`.

**C4** (`move.forward`), after the old node said that its stack is still stopped:

| Step | On failure |
| --- | --- |
| Read the record: name, old environment, instance; no other stack of that name on the new one | rollback `portainer_stack_changed` / `recreate_failed`; nothing was moved |
| **Commit** that the move began and what the record must be again at the end, also without Git updates; `associate`; read back: new environment, `Status` 2, no webhook | no answer: `waiting_portainer`, asked again (the record may be on either environment); else rollback |
| **Commit** the time, then `start`, read timeout `portainer_deploy_wait(health)` | the table below |
| 2.45 with polling: record inactive again, because an active one is polled whatever `AutoUpdate` says | noted; a rollback then asks the new node whether the stack runs |

| Answer to `start` | Meaning, action |
| --- | --- |
| connection refused | not sent: `waiting_portainer` |
| 4xx with Portainer's error body | its checks refused, nothing ran: rollback, the new node is not touched |
| 5xx with Portainer's error body | `compose up` failed (A3; 2.45 `Status` 4, 2.39 leaves 2): rollback, the half-made containers are stopped and removed first |
| 200, no answer, an answer that is not Portainer's (a proxy), central restarted | the record decides: `Status` 1 on the new environment is started, 4 is failed. `Status` 2 or 3 says nothing: read again up to `portainer_deploy_wait`, then `portainer_deploy_unknown` |

**A proxy in front of Portainer answers for it** while it restarts: a 404 counts as "not found" only
with Portainer's own error body (JSON with `message`), and 502, 503 and 504 are no answer. Both mean
"ask again" in every step above, in the suspension of the Git updates and in the rollback.

`start` **writes the record when it ends, over any `associate` made meanwhile** (A4). So nothing is
associated back before it has settled: with `portainer_deploy_unknown` the record stays, the old
node is not started, a critical alert opens. A certain end is noted: the record is then made inactive
(polling) and could not be read a second time. "Start on the old node" is refused until the
time a start can take is over and the new node shows nothing running.

**Rollback:** settle, `stack.stop` and `stack.remove` on the new node, then the phase `record`: `associate`
back, inactive, read back. Only then does the old node start. If Portainer does not confirm it (four tries),
the state is `rollback_failed`, `blocked_by = portainer_stack_left`, with the alert: the same rule as a
`DELETE` that fails on the route `portainer`. A record deleted in Portainer is no obstacle.

**Back to the old node:** Portainer is asked before anything is stopped (`portainer_unavailable`). The
record goes back right before the identity (`switch_back`); if it cannot, the return is undone and
the stack starts again on the new node. **Confirmation:** nothing in Portainer; the agent removes the
old containers and volumes. **At the end**, wherever the stack is, "back 1" and "back 2" of 1.3 run
there, and move a record that was left on the other environment.

## 1.7 What was changed

`agent/` and the protocol need **no change**: a Docker node runs the operations a Portainer node runs.

| File | What |
| --- | --- |
| `migration/routes.py` | `choose(...)`, pure: the route; `lost(...)`: what a new stack does not have |
| `migration/move.py` | the route `portainer_move` |
| `portainer/updates.py` | suspend, put back, when |
| `migration/service.py`, `back.py` | gates, step `updates`, phase `record`, calls to the above. A rollback decided while waiting for Portainer now leaves that wait (it took it up again) |
| `portainer/client.py` | `raw_stack`, `set_auto_update`, `associate_stack`, `start_stack` |
| `portainer/sync.py` | the skip of 1.5, `write_lock` |
| `restores/service.py` | suspend and put back around the old stack of a restore on another node |

### Data model (revision `portainer_routes_backup`: `stack_migrations` and `restores`)

| Column | Type | Use |
| --- | --- | --- |
| `origin_auto_update` | LargeBinary, null | what to put back (`AutoUpdate`, active or not), sealed (`crypto.seal`); cleared once put back or dropped |
| `updates_state` | String(16), null | `suspended`, `restore_pending`, `restored`, `dropped` (1.3) |

`recreate_route` takes the new value `portainer_move` without a schema change. The `result` bag holds
`updates` (`kinds`, stack, instance, next try) and `move` (environments, how far it got).

### API contract for the web

- `GET /migrations/targets`: `migratable.reason` and `targets[].reason` lose `no_portainer`, gain
  `portainer_down`; `targets[].portainer` is null for a Docker node; new `targets[].route`:
  `portainer_move`, `portainer` or `agent`.
- `MigrationDetail.route`: new value `portainer_move`. `route_reason` may be `leaves_portainer`.
- `MigrationDetail.updates` and `RestoreOut.updates`: `{state, kinds: ["webhook" | "polling"]}` or null.
  `state`: `suspended`, `restore_pending`, `restored`, `dropped`. `kinds` is empty when only the
  record of a moved stack is still to be put right (then `state` is `restore_pending`).
- `MigrationDetail.steps`: new step `updates` between `definition` and `stop`.
- Failure reasons: `updates_not_suspended` (migration and restore), `portainer_stack_changed`
  (migration only).
  `restore_pending` is also the short state before the first try, so the page's text does not say
  that Portainer failed to answer.
- No new endpoint: `POST /migrations/{id}/portainer-retry` and `POST /restores/{id}/portainer-retry`
  also retry a pending put back at once. `can.portainer_retry` stays true only while a run waits for
  Portainer: for a put back the web looks at `updates.state` and at the user's role.
- `GET /stacks/{id}/claims` (it was there) gives the web two more things: the claim with this
  `migration_id` says what runs again on the node left (`detail.containers`: `state`,
  `restart_policy`; `stopped_at`), and `history[0].reason` is `migration` when the stack came to its
  node with a migration (`migration_return` after a return).

### Check rows

| Row | Level | When |
| --- | --- | --- |
| `nodes.portainer_down` | red | an instance this migration needs does not answer |
| `recreate.portainer_changed` | red | Portainer has the old stack under another name or environment, or (move) no longer |
| `recreate.portainer_move` | green | Portainer moves its own stack: id, Git link, webhook, access rules stay |
| `recreate.portainer_new_stack` | yellow | it becomes a new Portainer stack; `items`: what is lost (`git`, `webhook`, `updates`, `access`) |
| `recreate.leaves_portainer` | yellow | the agent recreates a Portainer stack, on a Docker node or on a Portainer node; `items` as above |
| `recreate.updates_suspended` | green | Git updates pause from the switch until the stack is settled; `items`: `webhook`, `updates` |
| `recreate.agent` | green | Docker arrival node: the agent is the normal way |
| `recreate.agent_route` | yellow | Portainer arrival node, but the agent recreates it |
| `recreate.definition_docker` | yellow | recreated from the Docker description |

`items` says `updates` for what `updates.kinds` calls `polling`. A yellow row has no `items` when the
old stack has nothing to lose.

### Texts (en / it)

The catalogs of the web are the reference; changed since the first draft: the sentence with what is
lost is a text of its own (`migration.portainerLost.list`), left out without `items`.

| Key | English | Italian |
| --- | --- | --- |
| `migration.checks.recreate.portainer_move` | Portainer moves its own stack to {to}, with its Git link, webhook and access rules. | Portainer sposta il proprio stack su {to}, con collegamento a Git, webhook e regole di accesso. |
| `migration.checks.recreate.portainer_changed` | Portainer no longer has this stack where Ferryway knows it. Check it in Portainer, then check again. | Portainer non ha più questo stack dove Ferryway lo conosce. Controllalo in Portainer, poi ripeti i controlli. |
| `migration.checks.recreate.portainer_new_stack` | Portainer creates a new stack on {to}. | Portainer crea un nuovo stack su {to}. |
| `migration.checks.recreate.leaves_portainer` | Ferryway recreates the stack on {to}, and Portainer no longer manages it. | Ferryway ricrea lo stack su {to} e Portainer non lo gestisce più. |
| `migration.checks.recreate.updates_suspended` | Portainer's Git updates ({items}) pause from the switch until you confirm or go back, so Portainer cannot start the old stack again. | Gli aggiornamenti da Git di Portainer ({items}) si fermano dal passaggio fino alla conferma o al ritorno, così Portainer non può riaccendere il vecchio stack. |
| `migration.checks.recreate.agent` | Ferryway's agent creates the stack on {to}. | L'agente di Ferryway crea lo stack su {to}. |
| `migration.portainerLost.list` | These are lost: {items}. | Si perdono: {items}. |
| `migration.stepNames.updates` | Pause Git updates | Pausa degli aggiornamenti da Git |
| `migration.moveStepNames.portainer` | Leave the stack in Portainer | Lo stack resta in Portainer |
| `migration.updates.pending` | Portainer's Git updates are still paused: Portainer has not put them back yet. Ferryway tries again every 2 minutes. If this message stays, check that Portainer answers. | Gli aggiornamenti da Git di Portainer sono ancora fermi: Portainer non li ha ancora riattivati. Ferryway riprova ogni 2 minuti. Se questo messaggio resta, controlla che Portainer risponda. |
| `migration.updates.record` (no `kinds`) | Portainer still shows this stack as it was during the switch. Ferryway tries again every 2 minutes. If this message stays, check that Portainer answers. | Portainer mostra ancora lo stack com'era durante il passaggio. Ferryway riprova ogni 2 minuti. Se questo messaggio resta, controlla che Portainer risponda. |
| `migration.updates.oldStack` (restore done, `suspended`) | Portainer's Git updates of the old stack stay paused, so that it does not start again on its original node. This lasts until you remove the old stack. | Gli aggiornamenti da Git di Portainer del vecchio stack restano fermi, così non riparte sul nodo di origine. Restano fermi finché non rimuovi il vecchio stack. |
| `migration.updates.blocked` (restore blocked, `suspended`) | Portainer's Git updates of this stack stay paused until the stack runs again on its original node. | Gli aggiornamenti da Git di Portainer di questo stack restano fermi finché lo stack non riparte sul nodo di origine. |
| `migration.failures.updates_not_suspended` | Portainer did not pause the Git updates of this stack, so the switch did not go on. Check that Portainer answers, then try again. | Portainer non ha fermato gli aggiornamenti da Git di questo stack, quindi il passaggio non è proseguito. Controlla che Portainer risponda, poi riprova. |
| `migration.failures.portainer_stack_changed` | The stack was changed or moved in Portainer in the meantime. Ferryway left it as it is there. Look at it in Portainer, then check again. | Nel frattempo lo stack è stato cambiato o spostato in Portainer. Ferryway lì non l'ha toccato. Guardalo in Portainer, poi ripeti i controlli. |
| `migration.blockedBy.portainer_stack_left_move` | Portainer has not put the stack back on {from}: it could still start it on {to}. | Portainer non ha rimesso lo stack su {from}: potrebbe ancora avviarlo su {to}. |
| `migration.status.keepInPortainer` | Check that Portainer answers. Do not delete the stack in Portainer: it is the original one. | Controlla che Portainer risponda. Non eliminare lo stack in Portainer: è quello originale. |
| `migration.confirm.alsoRemovedMove` | Also the stack's own networks. In Portainer the stack stays: it is the one that runs on {to}. | Anche le reti proprie dello stack. In Portainer lo stack resta: è quello acceso su {to}. |
| `migration.old.running` | The copy left on {node} is running again, or can start by itself: {items}. Ferryway stops it, and sends an alert if it cannot. If it still runs after a few minutes, stop it on the node. | La copia rimasta su {node} è di nuovo accesa, o può ripartire da sola: {items}. Ferryway la ferma e, se non ci riesce, manda un avviso. Se dopo qualche minuto è ancora accesa, fermala sul nodo. |
| `migration.old.stoppedAgain` | The copy left on {node} had started again. Ferryway stopped it again on {date}. | La copia rimasta su {node} era ripartita. Ferryway l'ha fermata di nuovo il {date}. |

`no_portainer` texts are removed from both catalogs. A stack recreated on a Docker node keeps the
labels Portainer's Compose gave it, so the stack page's `portainer_hint` ("looks like a Portainer
stack, but no registered instance matches it") would be wrong there: hide it when the stack's
last node change is a migration (the web reads `history[0].reason` of the claims).

On `portainer_move` a `rollback_failed` with `portainer_stack_left` has its own texts: the record in
Portainer is the original one and must not be deleted.

## 1.8 Tests

Unit (`central/tests/`). `fake_portainer.py` has `MovingPortainer`: both versions, webhook and polling
that really start the stack, a `start` that ends late and overwrites the record. `moving_fixtures.py`
ties it to the fake agents, and **every** test there fails if the stack runs on two nodes at any moment,
a record is associated during a start, or a `DELETE` names an environment that is not the record's.

- `test_migration_routes.py`: `choose`, the matrix, Portainer down, two instances.
- `test_portainer_updates.py`, `test_restore_updates.py`: 1.3, in a migration and in a restore.
- `test_migration_move.py`: 1.6, restart and silent Portainer at each step included.
- `test_migration_revision.py`: `portainer_routes_backup` up and down on SQLite and PostgreSQL.

End to end (`tests/e2e/routes.py`, called by `migration.py`; both Portainer lines through
`FW_PORTAINER_VERSION`; `FW_E2E_PART=routes` runs them alone). The stack of M1-M8 (`migration.py`) is a
Portainer text stack, so it takes the route `portainer_move` too:

| Proof | What |
| --- | --- |
| R1 | Docker → Docker: a Compose stack with `.env`; identical data; confirm; clean |
| R2 | Docker → Portainer: appears as a Portainer stack with the `.env` values, runs, old files kept on the old node |
| R3 | Portainer → Docker: the agent recreates it, no Compose file on the node; while it waits, a push, the webhook and the polling do not start the old stack; confirmed, the old record is deleted |
| R4 | same instance: a Git stack of two files with a webhook, polling, a login and an access rule: same id, Git link, webhook, access rule and values, identical data. Back to the old node with the data written on the new one. Again, to the confirmation: a push redeploys on the new node only |
| R5 | the same with a port taken on the new node, so that Portainer's `start` fails: the same old containers run again, the record is on the old environment and active, the webhook works there. **During the slowed final copy a push, a webhook call and more than one polling interval: no start on the old node.** A failing health check: M4 |
| R6 | two instances: new stack there, old record deleted only after the confirmation |
| Restore | a Git stack restored on another node: the old stack's updates stay paused, a push does not start it; once it is deleted in Portainer nothing is put back |

In every proof the Docker events of both engines say that the stack never ran on two nodes. The Git
server asks for a login and the image is in a registry of each engine: Portainer's Git redeploy always
pulls, and with a local-only image it fails before starting anything. The controls (webhook and polling
do start a stopped stack) come first.

What the real Portainer does and the fake did not know:

- `associate` makes the API key's user the author, sets a new creation date and clears who changed the
  stack last;
- the webhook answers 409 while the stack is deploying (2.45);
- 2.39: the kind of login (`RepositoryAuthorizationType`) can only be set by `POST /stacks/{id}/git`, a new
  stack has always kind 0. The field is accepted, and kept by the pause: the repository is cloned with the
  same kind afterwards. The look at the last commit always signs in with kind 0. 2.45 has one kind only.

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

### Data model (revision `portainer_routes_backup`)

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

**As built (24 Dec), beyond the above:**

- `copies[].status` is `ok` or `unchecked`; `copies[].destinations` is `[{destination_id, name}]`.
- `POST /backups` takes an optional `{recreate: <destination id>}`: as for the catalog copy, a
  repository that held copies and is gone (`repository_missing`) starts again only on request.
- `GET /api/v1/portainer-backups/removed` (all roles): `[{instance_id, instance_name, copies}]` of
  the instances removed from Ferryway. Download and password work for them too.
- An archive that comes back **in clear** although a password was sent is refused
  (`archive_unknown_format`), not kept as "not checked": it would hold every secret.
- A run that ended for a reason of its own has one of these as `failure_reason`, no alert:
  `interrupted`, `central_restarted`, `backup_disabled`, `no_destination`.
- `moved_since` leaves out a stack that came back to the node it was on. The notice after a restore
  is the alert `portainer_stack_elsewhere` (medium, lasting, per stack and old node); it waits for the
  migration to be closed, and is not raised again for a record whose notice an administrator closed.
- The weekly check's alert is `integrity_check_failed` with the variant `portainer`; the target is
  `portainer:<instance>:<destination>` without dashes. The Maintenance page does not list it.
- A written copy asks for a catalog copy, so that a recovery knows it.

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
  key vectors in Python and Go; the revision on both databases; catalog export.
- End to end (`tests/e2e/portainer_backup.py`, both lines): PC1 a scheduled and a manual copy; a
  known environment value is in no file of the destination, of `data/` or of the logs; PC2 download,
  password, restore into an empty Portainer of the same line: the stack, its value, the user and
  Ferryway's API key are back; PC3 Portainer off: alert, then resolved; PC4 the offline tool opens
  the archive without the central.

---

# File ownership and order

**Step 0, builder 1, one small commit before the two start:** revision
`portainer_routes_backup` with the columns of 1.7 and the tables of 2.2, their models
(`db/models_migration.py`, `db/models_restore.py`, new `db/models_portainer_backup.py`), and
`PortainerSync.write_lock`.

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

Points 1 to 6 were about the routes. The owner answered them on 22 Dec (top of Part 1); point 6 fell
with the migrate call.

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
