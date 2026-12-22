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
official documentation are cited where a run cannot show a point.

Two builders can start from it: **builder 1** Part 1 (migration routes), **builder 2** Part 2
(configuration backup). File ownership is at the end.

---

# Part 1 – Migration routes

## 1.1 What Portainer's migrate call does

`POST /api/stacks/{id}/migrate` with `{EndpointID, SwarmID?, Name?}`. Portainer documents it as
"re-create the stack inside the target environment before removing the original stack" (API
description in `api/http/handler/stacks/stack_migrate.go`, tags 2.45.5 and 2.39.9), and says that
it "does not relocate the content of any persistent volumes" (documentation source,
`user/docker/stacks/migrate.md`, branches 2.45 and 2.39).

| Question | Answer | Evidence |
| --- | --- | --- |
| What moves | The stack's record: same id, Compose file, environment values, access rules, Git link, webhook id. Same for stacks made from text, an uploaded file or Git | S1, S7 |
| What does not | Volume data (a new empty volume is created), the containers' writable layers, anonymous volumes. External networks and local images must already be there | S1, S2 |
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

## 1.2 The conflict with the owner's rules

Used as the switch, the call breaks two fixed rules:

- **"The old stack stays intact until the final confirmation."** The call deletes the old
  containers in the same request (S2). Migrating back creates new ones: files in the
  containers' own layer and in anonymous volumes are lost (S2b).
- **"A stack never runs on two nodes."** Kept only if Ferryway stops the source first; the call
  alone runs both (S1), and with a silent source agent it leaves both running (S5).

**A sequence that uses the call and respects the rules exists, at a price** (M1): Ferryway
switches as today with a second, temporary Portainer stack on the arrival node, and calls
`migrate` only at the final confirmation, after deleting the temporary stack.

- It costs a **second stop at the confirmation**, whose containers are created anew: what the new
  containers wrote in their own layer or in anonymous volumes since the switch is lost (M1).
- If that deploy fails, a stack the user has already confirmed is **down on both nodes** (M2).
- If the old node does not answer, the stack runs on the new node while Portainer's record still
  points to the old one, and only one more stop repairs it (M3).

**What this design adopts instead: `associate` + `start`.** Two documented calls of the same API
give what the owner wants from `migrate` (the same Portainer stack, moved) without its deletion:

1. `PUT /api/stacks/{id}/associate?endpointId=<new>&orphanedRunning=false` moves the record and
   its access rules to the new environment and marks it inactive. It touches no container (A1).
2. `POST /api/stacks/{id}/start?endpointId=<new>` runs `compose up` there from the files
   Portainer keeps.

The result has the same id, file, environment values, access rules, Git link and webhook (A1,
B1), also for a Git stack of several files with an `env_file` (B4), which today's create route
cannot express. The old containers are the same ones, stopped, until the confirmation (A1, B1).
A rollback associates back and starts **the same containers**, with their writable layer and
anonymous volumes (A2, B1). Only the new node's agent is called: the old node may be silent (B1).

Two limits, stated plainly:

- Portainer describes `associate` as "Associate an orphaned stack to a new environment". It
  accepts a stack that is not orphaned on 2.39.9 and 2.45.5 (administrator only), but that use is
  not documented. The route is therefore used only on the supported lines
  (`client.SUPPORTED_VERSIONS`), re-proven by the end-to-end test at each new line, and falls back
  to today's create route when `associate` is refused (nothing has changed at that point).
- It is **not** the call the owner named. This is owner question 1, with this default.

`associate` also writes the record's creation date and author (source): the author becomes the
user of Ferryway's API key, and later webhook redeploys run with that user's rights.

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
  sent with a stack is ignored (`Stack.AutoUpdate.Interval` is deprecated; migration
  `backfillSourceInterval_2_44_0`).

So Ferryway **suspends Git updates before the stop** and puts them back where the stack ends up:

| Step | Call | Stops |
| --- | --- | --- |
| 1 | `POST /api/stacks/{id}/git` with everything as read and `AutoUpdate: null` | the webhook (404 while suspended, B2); on 2.39 also the polling |
| 2 | `PUT /api/stacks/{id}/associate?endpointId=<its own environment>&orphanedRunning=false` | polling on 2.45 (B3): the record becomes inactive, no container is touched |
| back | `POST /api/stacks/{id}/git` with the saved `AutoUpdate`; the start, or `associate` with `orphanedRunning=true`, makes the record active | – |

Rules for that call, because it rewrites what it is given:

- `Env` is replaced by the request's: send the values just read, never an empty list.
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

## 1.4 Route matrix

"Agent" is the Ferryway agent, "Portainer" the central's call. In **every** row the old stack is
stopped by the old node's agent (`stack.stop{RELOCATE}`, policy "no"), the data travels in the
final cold copy, and the containers and volumes on the old node are removed by the agent's
`stack.remove` only after the confirmation.

| From → to | Route (`recreate_route`) | Definition | Created on the arrival by | Old Portainer record |
| --- | --- | --- | --- | --- |
| Docker → Docker | `agent_compose`, or `agent_description` | Compose files read from the old node, saved with the copy; else the Docker description | agent `restore.stack.recreate` | none |
| Docker → Portainer | `portainer` when one self-contained Compose file; else `agent_compose` / `agent_description` (yellow) | the same, sent as text with the `.env` values | Portainer create from text; else the agent | none |
| Portainer → Docker | `agent_description` (yellow) | Docker description saved with the copy; Portainer's file stays downloadable from the stack page | agent | kept, updates suspended, until the confirmation; then `DELETE` |
| Portainer → Portainer, **same instance** | **`portainer_move`** (new) | Portainer's own files, not sent by Ferryway | `associate` + `start` | **moved**: it is the new stack's record; never deleted |
| Portainer → Portainer, **other instance** | `portainer`; else the agent (yellow) | file and values read from the old instance, saved with the copy | Portainer create from text on the other instance | kept, updates suspended, until the confirmation; then `DELETE` |

What the create route loses for a stack that comes from Portainer (it becomes a new text stack):
its id, Git link, webhook, automatic updates and access rules. The checks show it as the yellow
row `recreate.portainer_new_stack`. No call moves a stack between two instances.

Rollback before C6, and what differs per route:

| Route | After the arrival stop (the gate) | Then |
| --- | --- | --- |
| `agent_*` | `stack.remove{key, hold}` on the arrival | `stack.start{HELD}` on the old node, updates put back |
| `portainer` | Portainer `DELETE` of the stack made there, then `stack.remove` | the same |
| `portainer_move` | `associate(old, orphanedRunning=true)`, then `stack.remove`. **No `DELETE`** | the same |

"Back to the old node" and the confirmation follow the same table: on `portainer_move` the return
suspends updates, stops the new node, switches the identity back, associates the record back and
starts the old containers; the confirmation has nothing to delete in Portainer.

**Never `DELETE` a moved record.** For an administrator, Portainer treats a `DELETE` whose
`endpointId` is not the record's as removal of an orphan: it deletes the record and its files,
and removes the project's containers on the environment named in the call (B5). The step
`portainer` of today's cleanup (`_portainer_delete_old`), left as it is, would do exactly that to
the live stack: `origin_portainer_stack_id` and the live stack's id are the same number here.

## 1.5 The switch on `portainer_move`

Step names are those of P14, with one new step, `updates`, before `stop`. It runs for every route
whose old stack is a Portainer stack.

| Step | What | On failure |
| --- | --- | --- |
| `recheck`, `definition` | as today; also reads the record: it must be on the old environment | back to `precopied` |
| `updates` | when the stack has a Git link: save `AutoUpdate` encrypted, **commit**, then suspend (1.3) and verify | put back; `precopied`, `updates_not_suspended`; nothing was stopped |
| `stop`, `final_copy`, `data`, `address_probe` | as today | rollback |
| `recreate` | `associate(new, false)`, read back (`EndpointId` new, `Status` 2), store `portainer_create_sent_at`, then `start` | see below |
| `health`, `switch` | as today; the identity switch keeps `portainer_stack_id` | rollback |
| `close` | put updates back on the new environment | never a rollback: `updates_state = restore_pending`, retried every 2 minutes, yellow on the page |

`start` details:

- It is synchronous: read timeout `portainer_deploy_wait(health)`, not the client's 10 s.
- **A running `start` writes the record when it ends, over any `associate` made meanwhile**
  (A4): never associate back before it has settled. This is the existing gate
  `_arrival_settled`, with this reading of the record:

  | Record | Meaning |
  | --- | --- |
  | `Status` 1, new environment | started |
  | `Status` 4 (2.45) | failed |
  | an HTTP error answer to `start` itself | failed |
  | `Status` 2 and no answer (lost connection, central restarted) | still running **or** failed on 2.39: wait `portainer_deploy_wait`, then `unknown` → `rollback_failed`, `portainer_deploy_unknown` (existing rule) |

- After a failed `start` (A3): 2.45 sets `Status` 4 and refuses another one (409) until
  `associate` resets the record; 2.39 leaves `Status` 2. On both the half-made containers must be
  removed before a new start. The rollback does both.
- `associate` refused or unknown while the record is still on the old environment: nothing has
  changed, use the create route (`portainer`) when the definition allows it, else roll back.
- Every step reads the record first, so a central restart resumes it.
- "Start on the old node" in `rollback_failed` associates the record back first; when Portainer
  does not answer it is refused with `portainer_unavailable` (as today while Portainer cannot be
  read). An instance removed from Ferryway no longer counts.
- After a recovery, updates still suspended are put back only once the recovery hold is confirmed.

**Portainer matching must not interfere.** `PortainerSync._apply_stacks` matches by environment.
From `associate` to C6 the record is on the new environment and the stack still on the old
node: the five-minute run would unlink it (`kind` compose, no `portainer_stack_id`) and read the
definition again. It must skip stacks with a migration in `switching`, `rolling_back`,
`rollback_failed`, `returning`.

## 1.6 What exists and what changes

Already there and unchanged: the state machine, all seven agent types, `restore.stack.recreate`
from Compose files and from the description, the create route with its deploy wait, checks,
retention, recovery hold. `agent/` and the protocol need **no change**: a Docker node runs the
operations a Portainer node runs, and Docker → Docker is the agent route that already exists as
the fallback.

What keeps migration to Portainer nodes today is only the gates in
`central/src/ferryway_central/migration/service.py`.

| File | Change |
| --- | --- |
| `migration/service.py` `_node_problem`, `_migratable`, `targets` | drop `no_portainer` as a refusal. `portainer_down` only when this migration needs that instance: the old stack is a Portainer stack, or the route creates or moves through it |
| `migration/service.py` `_route` | today it answers `portainer` whenever the definition allows it, **without looking at the arrival node**. New order: `portainer_move` when the stack is a Portainer stack, both nodes are matched to the same instance and the version is supported; `portainer` when the arrival node is matched and the definition allows it; else the agent. Kept in a pure function `migration/routes.py: choose(...)` |
| `migration/portainer_steps.py` (new) | suspend, put back, move, move back, settle; `service.py` only calls it (it has 4,655 lines already) |
| `migration/service.py` rollback, `_portainer_delete_old`, `_delete_arrival_portainer`, `_switch_back`, `_identity_switch` | the `portainer_move` column of 1.4; a guard in one place: no `DELETE` when `recreate_route = portainer_move`, and before any other `DELETE` the record's `EndpointId` must be the one in the call |
| `migration/model.py`, `checks.py`, `plan.py` | step `updates`, reasons, rows and flags below. `updates` is cancellable |
| `portainer/client.py` | `stack_raw` fields (`GitSourceId`, `AutoUpdate`), `associate_stack`, `start_stack` (own timeout), `update_git`; `PortainerStack.auto_update` with `repr=False` |
| `portainer/sync.py` | the skip of 1.5 |
| `restores/service.py` | the same suspend and put back around an origin held by a restore on another node (1.3) |
| `db/` | revision 0014 (below) |
| `web/` | texts and rows below; route name; the updates notice |
| `docs/manual/migration.md`, `nodes.md` | "Migration works between nodes that are both in a registered Portainer" is no longer true |

### Data model (revision 0014, `stack_migrations`)

| Column | Type | Use |
| --- | --- | --- |
| `origin_auto_update` | LargeBinary, null | the saved `AutoUpdate`, sealed (`crypto.seal`); cleared once put back or at the end |
| `updates_state` | String(16), null | `suspended`, `restored`, `restore_pending`, `dropped` (create route after the confirmation) |

`recreate_route` is a String(32) and takes the new value `portainer_move` without a schema change.
For a held restore the same two columns are added to `restores`.

### API

- `GET /migrations/targets`: `migratable.reason` and `targets[].reason` lose `no_portainer`, gain
  `portainer_down`; `targets[].portainer` stays null for a Docker node; new `targets[].route`
  (best guess: `portainer_move`, `portainer`, `agent`).
- `MigrationDetail.route`: new value `portainer_move`; new
  `updates: {state, kinds: ["webhook" | "polling"]} | null`.
- Failure reasons: `updates_not_suspended`, `portainer_move_failed`. No new endpoint;
  `portainer-retry` also retries a pending put back.

### Check rows

| Row | Level | When |
| --- | --- | --- |
| `nodes.portainer_down` | red | an instance this migration needs does not answer |
| `recreate.portainer_move` | green | the same Portainer stack moves, with id, Git link, webhook, access rules |
| `recreate.portainer_new_stack` | yellow | it becomes a new Portainer stack; `items`: what is lost (`git`, `webhook`, `updates`, `access`) |
| `recreate.leaves_portainer` | yellow | a Portainer stack goes to a Docker node: Ferryway, not Portainer, manages it there |
| `recreate.updates_suspended` | green | Git updates pause from the switch until the stack is settled |
| `recreate.agent_route` | yellow | unchanged, but **not** for a Docker arrival node, where the agent is the normal way (green `recreate.agent`) |

### Texts (en / it)

| Key | English | Italian |
| --- | --- | --- |
| `migration.checks.recreate.portainer_move` | Portainer moves this stack to the new environment and keeps its Git link, webhook and access rules. | Portainer sposta questo stack nel nuovo ambiente e ne mantiene collegamento Git, webhook e regole di accesso. |
| `migration.checks.recreate.portainer_new_stack` | Portainer will create a new stack. These are lost: {items}. | Portainer creerà un nuovo stack. Si perdono: {items}. |
| `migration.checks.recreate.leaves_portainer` | The new node is not in Portainer: Ferryway recreates the stack there and Portainer no longer manages it. | Il nuovo nodo non è in Portainer: Ferryway ricrea lì lo stack e Portainer non lo gestisce più. |
| `migration.checks.recreate.updates_suspended` | Automatic Git updates pause during the switch, so Portainer cannot start the old stack again. | Gli aggiornamenti automatici da Git si fermano durante il passaggio, così Portainer non può riaccendere il vecchio stack. |
| `migration.checks.recreate.agent` | The Ferryway agent recreates the stack on the new node. | L'agente di Ferryway ricrea lo stack sul nuovo nodo. |
| `migration.steps.updates` | Pause Git updates | Ferma gli aggiornamenti da Git |
| `migration.updates.pending` | Git updates are still paused: Portainer did not answer. Ferryway tries again every 2 minutes. | Gli aggiornamenti da Git sono ancora fermi: Portainer non risponde. Ferryway riprova ogni 2 minuti. |
| `migration.failures.updates_not_suspended` | Portainer did not pause the Git updates of this stack. Nothing was stopped. | Portainer non ha fermato gli aggiornamenti da Git di questo stack. Nulla è stato fermato. |
| `migration.failures.portainer_move_failed` | Portainer could not start the stack on the new environment. | Portainer non è riuscito ad avviare lo stack nel nuovo ambiente. |

`no_portainer` texts are removed from both catalogs. A stack recreated on a Docker node keeps the
labels Portainer's Compose gave it, so the stack page's `portainer_hint` ("looks like a Portainer
stack, but no registered instance matches it") would be wrong there: hide it when the stack's
last node change is a migration.

## 1.7 Tests

Unit (`central/tests/`, with `fake_portainer.py` extended by `associate`, `start`, `git`, a
`Status`, and a `start` that ends late):

- `test_migration_routes.py`: `choose` for the matrix, Portainer down on each side, unsupported
  version, two instances.
- `test_migration_move.py`: happy path; `associate` refused → create route; `start` 500; `start`
  answer lost (`Status` 1, 4, 2); central restart at each step; rollback never associates before
  the start settled; **no `DELETE` in any path of `portainer_move`** (the fake fails the test on
  one); the matching run between `associate` and C6 leaves the stack linked.
- `test_portainer_updates.py`: both API shapes (`GitSourceId` present or not), environment values
  sent back whole, saved value sealed and cleared, webhook id absent from logs, audit, errors.
- `test_migration_revision.py`: 0014 up and down on SQLite and PostgreSQL.

End to end (`tests/e2e/migration.py`, both Portainer lines through `FW_PORTAINER_VERSION`):

| Proof | What |
| --- | --- |
| R1 | Docker → Docker: a two-file Compose stack with `.env`; identical data; confirm; clean |
| R2 | Docker → Portainer: appears as a Portainer stack, runs, old files kept on the old node |
| R3 | Portainer → Docker, and "back to the old node" from there |
| R4 | same instance: a Git stack with a webhook. **A push and a webhook call between the stop and C6, and again before the confirmation: no start event on the old node.** Same id and webhook after; the old container ids unchanged until the confirmation; after it Portainer still has the stack |
| R5 | R4 with a failing health check: the same old containers run again, the webhook works on the old node |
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
| Size and time | 18.5 kB and 0.2–0.3 s with three small stacks. Git stacks add a clone of their repository each: it can become large | K1, FAQ "Why is my Portainer backup so large?" |
| Effect on a running Portainer | No container touched. Every other call that writes waits while the backup runs, up to 1 minute, then 408. **2.39 closes its database during the copy**: reads with a valid key can get 401 for a moment (18 of 2,253 reads during 13 backups; none without a backup). 2.45 copies it open: no read failed | K3, `reads.py`, source `api/datastore/backup.go`, `offlinegate.go`, `server.go` |
| **During a deployment** | **The backup waits for every running write call to end, and new ones queue behind it**: with a 12 s health check, the backup took 18.9 s and a small unrelated write 17.9 s | K4 |
| **Is a 200 proof of a good archive?** | **No.** Portainer names its work folder by the second and deletes it after the answer: of 40 backups sent one right after the other to 2.45.5, 3 answered 200 **without `portainer.db`** and 2 failed; 1.1 s apart all 40 were whole. Such an archive restores to an empty Portainer with no error (this is how it was found). Not seen on 2.39.9, whose code names the folder the same way | `rapid.py`, source `api/backup/backup.go` |
| On Portainer's volume | While it runs, a clear copy is under `/data/backup`; afterwards no file is left | K1, source |
| Restore conditions | Only an instance **without an administrator**: 400 otherwise. The setup token of its log is needed (403 without it; since 2.39.4 and 2.43). Portainer locks itself 5 minutes after its first start if nothing was set up. Wrong password: 500, nothing changed | K5, FAQ "setup token" |
| After a restore | Portainer loads it by itself within a second, the container keeps running. Same users, API keys, certificate and agent keys: environments and Ferryway's saved key work at once | K5 |
| Version | An archive goes into the same version or a newer one. 2.45.5 into 2.39.9: Portainer accepts it, then **does not start any more** ("database schema version does not align"). 2.39.9 into 2.45.5 works | K6 |
| CE against Business | CE: this call and the download only. Scheduled local backup, S3 and Azure are Business features, so CE has no schedule of its own | documentation source, `admin/settings/general.md`, branches 2.45 and 2.39 |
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
  `catalog/` and `repos/`. The node route reaches `repos/` only, so no agent can read it. The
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
    get 401, which `client.py` reports as `key_refused`. A 401 that arrives while a backup of that
    instance runs is asked again afterwards, never recorded or alerted.
- **PB7 Nothing is written while the central is held after a recovery**, as for catalog copies: the
  old central may prune the same repository.
- **PB8 Every archive is opened and checked before it counts as a copy**, because a 200 is not
  proof (2.1). `portainer/archive.py` decrypts it block by block in memory, never to disk, reads
  the tar to its end and requires a non-empty `portainer.db` (or `portainer.edb`) and
  `portainer.key`; else `archive_incomplete`, one more try after 5 seconds, then the alert. The format and a proven
  reader with the central's own `cryptography` 51.0.1 are in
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
  name explicit snapshot ids, then prune. Two encrypted archives of the same state share nothing (K1): the space is
  copies × size.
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
  archive without the database, unknown header, wrong password, one destination down, alert opened and closed, `moved_since`);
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
`0014_portainer_routes_backup.py` with the columns of 1.6 and the tables of 2.2, their models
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
builder must keep the `portainer_move` rows of 1.4.

---

# Owner questions (defaults adopted)

1. **La chiamata di migrazione di Portainer cancella i vecchi container appena parte il nuovo
   stack**: contrasta con «il vecchio stack resta intatto fino alla conferma». Si può usare solo
   alla conferma finale, con un secondo fermo e il rischio di restare spenti su entrambi i nodi se
   Portainer fallisce lì (M1, M2). Default: tra due ambienti dello stesso Portainer si usano altre
   due sue chiamate, `associate` e `start`: lo stack di Portainer si sposta (stesso id, Git,
   webhook, permessi) e i vecchi container restano intatti. Portainer documenta `associate` per gli
   stack «orfani»: funziona su 2.39.9 e 2.45.5, va riprovata a ogni nuova versione. Alternativa:
   la chiamata di migrazione alla conferma, con il secondo fermo.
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
6. **Portainer non risponde durante il ritorno indietro.** Default: come per la regola 51 del
   contratto, `rollback_failed` e decide l'amministratore, invece di riaccendere il vecchio nodo con
   lo stack di Portainer ancora sul nuovo.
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
