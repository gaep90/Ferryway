# Phase 2 web design: stack migration

> **Superseded in part by `docs/dev/phase2-design.md`** (the single phase 2 contract: names,
> field numbers, check ids, API, data model). Where they differ, that document wins; its
> "Decisions" P1–P34 list what changed here. This document stays as rationale and evidence.

The web side of phase 2 (specification, "Migration", "Web interface" and the phase 2 proofs):
the migration wizard, where it is reached from, the list of migrations, the Overview card, the
texts in English and Italian, accessibility, the phone layout and the browser test additions.

Owner decisions this design follows (specification, decision log, 1 Dec unless noted):

- a migration runs only between nodes registered in a Portainer;
- it uses the volume backup, and makes a new one when there is no recent one;
- a hot copy is acceptable except for databases ("databases are copied cold only, also in a
  migration"); a short final stop copies the last differences;
- a stack never runs on two nodes at once;
- external networks are read on the old node and recreated identical on the new one;
- locally built images are copied from the old node to the new one, **with a warning before
  starting**;
- published ports are checked free on the arrival node before starting;
- reverse proxy: a reminder only in the first version;
- interface rules: a destructive or overwriting action asks for the typed stack name; a state is
  text plus icon, never colour only; every error says what happened and what to do; light and
  dark theme; on a phone the state is consulted, the wizards are designed for a large screen;
- step-up (2FA code again) for "in-place restore and migration" (specification, Security);
- the top navigation bar of 16 Dec (groups Work, Infrastructure, System) and the fonts of 16 Dec:
  this design adds pages and one navigation entry only, it does not restyle the shell.

The specification's phases A (checks), B (pre-copy), C (switch) and D (closing), the rollback and
the "back to the old node" command are "Proposta" text: this design refines them for the web and
lists every addition as an owner question.

Scope: `web/` only. The central and agent designs of phase 2 are written in parallel; the API
this page needs is written below as **assumed contract, to reconcile with the central design**.
Where the central design names things differently, the central design wins and this document is
updated at the integration.

## Reuse

The migration pages follow the restore pages (stage 10) and reuse their parts:

| Part | Reused from | Change |
| --- | --- | --- |
| Check list (icon, text, sr-only level, accept tick) | `components/restore/CheckList.vue` | Generalised: takes the checks and a slot per check for its control (macvlan interface picker, image list). The restore wizard keeps its behaviour; its own ticks move into its slot. |
| Typed name + step-up | `TypedNameDialog.vue`, `StepUpDialog.vue` | None: typed name in the page (as the restore wizard does), then the step-up dialog with a one-line summary. |
| Polling | `lib/polling.ts` (`usePolling`) | 2 s while something runs, 10 s otherwise, stopped on final states (stage 6 pattern). |
| Child operations with links to Activity | `RestoreProgressView.vue` children list | Same list, migration child types named in `migration.childTypes`. |
| Progress per child (`progress.percent`) | stage 6 operation progress | Shown as a progress bar per volume during the pre-copy. |
| Error texts | `lib/errors.ts` (`errorKey`, `CODE_KEYS`, `ErrorContext`) | New context `migration`, new codes (below). |
| Copy buttons for addresses | `components/CopyButton.vue` | None. |
| Overview card | `components/overview/OverviewCard.vue` | None. |

New files (web):

- `src/lib/migrations.ts`: types, API calls and pure helpers (`phaseOf`, `checksStale`,
  `readiness`, `summaryLines`, `reminderLines`), like `lib/restores.ts`;
- `src/views/MigrationsView.vue` (`/migrations`, menu page);
- `src/views/MigrationTargetView.vue` (`/stacks/:id/migrate`, admin: choose the arrival node);
- `src/views/MigrationView.vue` (`/migrations/:id`: checks, pre-copy, switch, result, pending
  confirmation, closing; one page rendered from the migration's state);
- `src/components/migration/`: `MigrationSteps.vue` (the step indicator), `MacvlanPicker.vue`,
  `LocalImages.vue`, `ProxyReminder.vue`, `MigrationBanner.vue` (stack page),
  `PendingMigrations.vue` (Overview card body and list rows);
- `src/__tests__/migrations.test.ts`, `migration-view.test.ts`, `migration-fixtures.ts`.

## Routes and navigation

| Path | Name | Who | Content |
| --- | --- | --- | --- |
| `/migrations` | `migrations` | every role | Migrations open and past; for administrators the stacks that can be migrated |
| `/stacks/:id/migrate` | `migration-target` | admin (`meta.admin`) | Step 1: choose the arrival node |
| `/migrations/:id` | `migration` | every role (actions admin only) | Steps 2 to 5 and the closing, from the migration's state |

- **One URL per migration.** A pre-copy can take hours and the user comes back from Activity,
  the Overview or the stack page, maybe from another browser. Nothing of the wizard lives in a
  component `ref` beyond what is being typed: the step shown, the accepted warnings, the macvlan
  interface choices and the local-image acknowledgement are read from the migration (the central
  keeps them on the plan, `choices`). Reloading the page or opening it elsewhere shows the same
  thing. This differs from the restore wizard, whose steps 1 to 3 are local state, because a
  restore plan lives minutes and a migration days.
- **Navigation entry:** one item in `NAV` (`lib/navigation.ts`), group Work, after Restore:
  `{ name: "migrations", label: "nav.migration", icon: ArrowRightLeft, prefix: true }`. `NAV` is
  the single list of entries on `main` and, as of `a8465df`, still on the branding branch; if the
  top bar of 16 Dec ends up with another list, the entry goes there instead, with the same name,
  label and icon. Nothing else of the shell changes. `prefix: true` keeps the entry
  marked on `/migrations/:id`. The target page `/stacks/:id/migrate` belongs to the stack: the
  Stacks entry stays marked there (its path starts with `/stacks/`).
- The observer meets `/stacks/:id/migrate` like any admin route (on the branding branch: the
  access-denied page).

## Where a migration is reached from

1. **Stack page, header.** For an administrator, a secondary button **Migrate to another node**
   (icon `ArrowRightLeft`) in the header row of the stack page, next to the kind, node and health
   labels. It opens `/stacks/:id/migrate`. It is disabled, with the reason as visible text under
   it (`aria-describedby`), when:
   - a migration of this stack is open (then the banner below links to it);
   - the stack is `missing` (its node is lost: a full restore on another node is the way, with a
     link to the restore wizard);
   - the central says the stack cannot be migrated (`migratable.reason`, below), for example its
     node is not in a registered Portainer.
   The header is the place because a migration concerns the whole stack, not one tab. The
   restore keeps its place in the Backups tab.
2. **Stack page, banner.** While a migration of the stack is open, a banner above the tabs
   (`MigrationBanner.vue`, every role):
   - running (checks, pre-copy, switch): "A migration of this stack to node {to} is in progress"
     with **Open the migration**;
   - waiting for the final confirmation: "This stack moved to node {to} on {date}. Its old copy
     is still stopped on node {from}" with **Open the migration**; after 7 days the banner turns
     to the warning tone and says how long it has waited;
   - rolled back or failed with something to do (prepared volumes on the arrival node, stack
     stopped on both nodes): the matching sentence and the link.
3. **Activity.** Every operation of a migration carries `migration_id` (the parent and its
   children). The Activity list shows **Open the migration** on those rows (as
   `restore.links.openRestore` for restores) and the operation page shows a "Migration" line in
   its details with the same link. Operation types and step names have their own texts.
4. **Overview.** The card "Migrations" (below), with each open migration linked.
5. **Menu page `/migrations`.** The list of all migrations, and for administrators the stacks
   with a **Migrate** link each (as the Restore page lists stacks to restore).
6. **Alerts.** The 7-day reminder and the rollback alerts link to `/migrations/:id` (the
   alert's link field; the alert texts are central catalog work).

Remnants (stage 10): a full restore on another node leaves a "Left on another node" block on the
stack page (`StackRestores.vue`, claims of kind `remnant`). The old stack of a migration waiting
for confirmation is **not** shown there: its claim carries `migration_id`, and the restore block
filters out claims with a `migration_id`. The migration banner and the migration page show it,
with **Confirm and clean up the old node** instead of the restore's "remove by hand" and
"Forget". A migration that ended in "back to the old node" leaves the stack's copy on the arrival
node in the same way: shown on the migration page, not in the restore block.

## The wizard

Five steps, shown as an ordered list at the top of every migration page (`MigrationSteps.vue`,
`aria-current="step"` on the current one, each step as number plus name, never colour only):

1. **Arrival node** (`/stacks/:id/migrate`)
2. **Checks** (`/migrations/:id`, states `checking`, `ready`)
3. **Pre-copy** (`precopying`, `precopied`)
4. **Switch** (`switch_checking`, `switching`, and the rollback states)
5. **Confirmation** (`pending_confirmation`, `cleaning`, `returning`, `returned`, `closed`)

`cancelled` and `failed` show the step where they stopped (`failure_step`, or the last step
reached: a plan cancelled at the checks stays on step 2), the step indicator marks that step as
"stopped" (icon plus text), and the page is read-only apart from **Try again** and, when
something was prepared, **Remove what was prepared**. `phaseOf` implements this mapping.

The page header always shows: "Migration: {stack}", "from {from} to {to}", the state badge
(icon + text), and the time of the last update. Below the header, one alert when something needs
the user (a red check, a failure, a long wait), then the step's content.

### Step 1: arrival node

- The stack summary: name, current node, kind, number of volumes and bind folders with their
  total size (from the last copy's manifest when known), database badge, published ports.
- One radio card per node, from `GET /migrations/targets?stack_id=`: name, Portainer badge with
  the environment name, architecture, agent version, connected or not. The stack's own node is
  not listed. A node that cannot be chosen is shown disabled with its reason as text:
  not connected; not in a registered Portainer; revoked; agent too old for migrations;
  architecture different from the current node (red at the checks anyway; shown here early).
- When no node can be chosen: "No other node can receive this stack" and the reasons above, with
  a link to Nodes.
- **Check this node** creates the migration (`POST /migrations`) and opens `/migrations/:id`.
  Creating it touches nothing on either node: it only runs the checks. The stack stays running.
- A migration of this stack already open: the page shows a link to it instead of the cards.

### Step 2: checks (phase A, the stack stays running)

The check list (generalised `CheckList.vue`): one row per check, icon (`CircleX` red,
`TriangleAlert` yellow, `CircleCheck` green) plus text, the level also in screen-reader text
("Blocking", "Needs confirmation", "OK"). Red rows first, then yellow, then green. While the
central checks, a status line "Checking the two nodes…" and the rows arrive as they are known
(polling every 2 s).

Red checks (specification table, "Esito che blocca"), each with what to do:

| Check id | Red when | What the text tells the user to do |
| --- | --- | --- |
| `nodes` | One of the two nodes is not reachable, or not in a registered Portainer | Bring the node back / register the Portainer environment, then **Check again** |
| `ports` | A published port of the stack is taken on the arrival node (lists `port/protocol` and, when the agent knows it, the container that holds it) | Free the port on the arrival node or choose another node |
| `networks` | A network with the same name exists on the arrival node with different settings (lists the differing fields: driver, subnet, gateway, range, options, labels) | Remove or rename that network on the arrival node |
| `macvlan` | The parent interface of a macvlan network does not exist on the arrival node | Choose the interface to use (picker below), then the check runs again |
| `images` | An image can neither be pulled on the arrival node nor copied | Push the image to a registry the node can reach, or make it available on the old node |
| `architecture` | The two nodes have different processor types (`amd64` / `arm64`) | Choose a node of the same type |
| `disk` | Free space on the arrival node does not cover the data plus the margin (shows data size, margin and free space) | Free space or choose another node |
| `names` | A stack, a container or a non-empty volume with the same name exists on the arrival node (lists them) | Remove or rename them on the arrival node |
| `binds` | A bind folder's path exists on the arrival node and is not empty (lists the paths) | Empty or move the folder on the arrival node |

Yellow checks, each with an **I accept** tick (the restore pattern). The specification defines
only the blocking outcomes; these are this design's additions (owner question 9):

| Check id | Yellow when | Text (meaning) |
| --- | --- | --- |
| `local_images` | Images built locally (the arrival node cannot pull them): owner decision "with a warning before starting" | The images are saved into the stack's repository and loaded on the arrival node; lists each image with its size; they stay in the repository and are available to later restores |
| `database_cold` | The stack has a database: no hot copy | The pre-copy uses the last cold copy, of {date}; the switch copies every change since then while the stack is stopped, so the stop can be longer |
| `no_cold_copy` | The stack has a database and no cold copy exists | Nothing can be pre-copied: the whole data is copied during the switch while the stack is stopped (shows the size) |
| `disk_unknown` | The arrival node could not report its free space | Free space could not be measured: the copy fails if the disk fills (owner question 10) |
| `definition_docker` | The saved definition was read from Docker, not from Portainer or the Compose file (stage 4 fallback) | The stack is created in Portainer from the definition read from Docker; settings that Docker does not show are lost (link: download the definition, stage 4 step-up) |

Green rows state what will happen, so the user reads the plan before starting: ports free;
networks to create (names) or identical networks reused; folders to create; "the last copy is
from {date}; a new hot copy will be made" (more than 24 h old) or "the copy of {date} is used";
macvlan interface found with the same name.

**Macvlan interface picker** (`MacvlanPicker.vue`). For each macvlan network of the stack the
check gives the parent interface on the old node and the interfaces present on the arrival node
(`params.network`, `params.parent`, `params.candidates`).

- Same name present: green, "uses {parent} on {to}", no control.
- Not present: red with a labelled `<select>` per network, "Interface on {to} for network
  {network} (was {parent})", the candidates listed and **no preselection**, even with one
  candidate (owner question 15). Choosing saves it on the plan (`PATCH /migrations/:id`,
  `choices.macvlan_parents`) and the central runs the check again; the row becomes green "uses
  {chosen} on {to} instead of {parent}". The specification's "if the interface has another name on
  the arrival node, Ferryway asks which one to use" is this picker.
- No candidate at all: red without picker, "No interface on {to} can carry this network".
- The containers' fixed addresses stay as in the definition: the green row says "The containers
  keep their addresses {ips}", so the user sees that the proxy needs no change (see the result).

**Local-image warning** (`LocalImages.vue`) is the `local_images` yellow with its list (image,
tag, size, which services use it). The tick reads "Copy these images to {to}". It sits here, on
the checks page, because the decision says "before starting": the pre-copy is the start.

**Actions of the step** (admin):

- **Check again**: runs all checks again (`POST /migrations/:id/check`).
- **Start the pre-copy**: enabled when no red is left, every yellow is accepted, and the results
  are less than 30 minutes old (restore rule `checksStale`); otherwise the button stays disabled
  and a line under it says which of these is missing. A plain confirmation dialog repeats what the
  pre-copy does ("the stack keeps running; volumes and networks are created on {to} and filled
  from the copy of {date}; images are copied") and starts it. No typed name and no step-up: the
  pre-copy changes nothing on the old node and only creates things on the arrival node that the
  `names` and `binds` checks proved absent (owner question 2).
- **Cancel the migration**: discards the plan (nothing was created yet).

### Step 3: pre-copy (phase B, the stack stays running)

A list of what runs, from the migration's child operations, each linked to its Activity page:

- the hot copy, when one is needed (a backup of kind "pre-copy", marked as such in the copy list
  of the stack: it does not count for retention and goes when the migration closes);
- per volume and bind folder: created on {to}, filled, a progress bar (`role="progressbar"`,
  `aria-valuenow`, the percent also as text) and the bytes written;
- external networks created;
- images saved to the repository and loaded on {to}.

The status line says "The stack keeps running on {from} during the pre-copy". **Cancel the
pre-copy** (admin) stops it; what was created on {to} stays there for a later attempt and is
listed, with **Remove what was prepared on {to}** (typed stack name; owner question 7).

When the pre-copy ends, the page moves on to step 4 by itself. A failed pre-copy shows what
failed, the stack still running on {from}, and **Try again** (a new plan from the same choices)
or **Cancel the migration**.

### Step 4: switch (phase C)

**Before the switch: checks again.** A port can be taken, a folder filled or a node lost during
a long pre-copy. On reaching `precopied` the central runs the checks again (state
`switch_checking`); the page shows the same list, with only the rows that changed since the
first run marked "changed". The central checks once more when the switch starts and refuses with
`checks_failed` if a red appeared in between: the page then shows the new list and the reason.

- A new red: the switch button is disabled, the alert says "Something changed on {to} since the
  checks: the switch cannot start", the row says what to do. Actions: **Check again**, **Cancel
  the migration** (prepared items stay, as above).
- A new yellow: it needs its tick again.

**The summary** (`summaryLines`), an ordered list in plain words, from the plan:

1. "The stack on node {from} is stopped and its restart policy is set to "no", so a restart of
   the node does not start it again."
2. "The last changes are copied while the stack is stopped." When the pre-copy is older than 24 h:
   "The pre-copy is from {date}: every change since then is copied now, so the stop is longer."
   with the action **Pre-copy again** (runs step 3 again; owner question 14).
3. "The volumes on {to} receive only the parts that changed."
4. "The stack is created on {to} through Portainer, from the saved definition." (macvlan: "with
   interface {iface} for network {network}")
5. "Ferryway checks that the stack on {to} is healthy."
6. "The stack moves to node {to} in Ferryway: rounds and history follow it, in the same
   repository."
7. "Nothing is deleted from {from}: the old stack stays stopped until you confirm."
8. "If a step fails before the stack moves, Ferryway removes the stack created on {to} and starts
   it again on {from}."

Then the stack's maximum downtime as configured (stage 6 backup setting), when the central
applies it to the switch: "If the stop lasts more than {minutes} minutes the switch is undone".

**Confirmation:** the typed stack name ("Type {stack} to confirm") and **Switch to {to}**
(danger button), then the step-up dialog with the summary "Stop {stack} on {from} and start it on
{to}". Both required by the specification (destructive action; step-up on migration).

**During the switch** (`switching`): the seven steps of phase C as a list, each with state (icon
plus text), start time and duration; a live line "Stack stopped for {duration}" counted from
`stopped_at` (the page clock, refreshed every second, the value announced only on step changes);
the child operations with their Activity links. No cancel button: once the old stack is
stopped, the way back is the automatic rollback (the central's rule; the restore's `canCancel`
pattern is replaced by the server's `can.cancel` flag).

**Rollback states:**

- `rolling_back`: "Step {step} failed: {reason}. Ferryway is removing the stack from {to} and
  starting it again on {from}."
- `rolled_back`: success-tone alert with a failure note: "The switch failed and was undone: the
  stack runs again on {from}." What failed, the downtime, "The volumes filled on {to} stay there
  for a faster next attempt", actions **Try again** and **Remove what was prepared on {to}** (typed
  stack name).
- `rollback_failed`: danger alert: "The switch failed and the stack could not be started again
  on {from}. It is stopped on both nodes." What failed on each side, then **Start the stack on
  {from}** (typed name + step-up). That action is refused while the arrival node does not answer
  (the stack could be running there; same rule as the restore's "start anyway", owner decision
  of 15 Dec): the button is then disabled with "Waiting for node {to} to answer, so that the
  stack never runs on two nodes".

### Step 5: result and confirmation (phases C7 and D)

**Result** (`pending_confirmation`), every role sees it, actions for administrators:

- Success alert: "{stack} now runs on {to}." Downtime, health, switch time.
- **Reverse-proxy reminder** (`ProxyReminder.vue`), the decision "a reminder only", with the old
  and the new address (specification, phase C step 7):

  | | Old | New |
  | --- | --- | --- |
  | Node | {from} | {to} |
  | Address | {old address} | {new address} |
  | Ports | {port/protocol list} | same ports |

  "If a reverse proxy or a DNS record points at {old address}, point it at {new address}." Each
  address has a copy button. Where an address comes from, see "Addresses" below; when one is not
  known the row says "not known to Ferryway" and the sentence uses the node name.
  Macvlan variant: "This stack has its own addresses on a macvlan network ({ips}): they moved
  with it, the reverse proxy needs no change." Both parts when a stack has both.
  A stack without published ports and without macvlan: "This stack publishes no port: nothing to
  change in a reverse proxy."
- "Rounds continue on {to} with the same repository and history." with a link to the stack.
- **The old stack on {from}:** "stopped, restart policy "no", containers and volumes kept" with
  the list (containers, volumes, bind folders) and their size.
- Waiting time: "Waiting for confirmation since {date}". After 7 days a warning: "The old stack
  has been kept for {days} days. Confirm when the new one works, or go back." (the central sends
  the reminder alert, specification phase D).

Actions (admin):

- **Confirm and clean up {from}**: dialog listing what is deleted on {from} (stack in Portainer,
  containers, volumes; bind folders are listed as "kept: remove by hand", owner question 16), "This
  cannot be undone", typed stack name, then step-up with summary "Delete the old copy of {stack}
  on {from}". State `cleaning` with its operation linked, then `closed` (owner question 3).
- **Back to {from}**: dialog with the warning of the specification, made concrete: "The stack is
  stopped on {to} and started again on {from}, with its data as it was at the switch ({date}).
  Everything written on {to} since then is lost." Typed stack name, then step-up. State
  `returning`, then `returned`; the copy on {to} stays stopped and intact (owner question 11) and
  is listed with **Remove what was left on {to}** (typed stack name, step-up).
- **Close without cleaning up** only when {from} is revoked, deleted or unreachable for more than
  a day: closes the migration and leaves whatever is on {from}; typed name, step-up, audit row
  (owner question 8).

The page after `closed`: a read-only record of the migration: the steps with times, downtime,
the checks as they were at the switch, the addresses, who confirmed and when.

## Addresses for the reminder

The catalog stores no node address (`nodes` has no address column; the agent's source address is
read at enrolment, for its rate limit, and not kept on the node). The reminder takes, for each node:

1. the **Public IP** of the node's Portainer environment (`Endpoint.PublicURL`, "URL or IP address
   where exposed containers will be reachable"), when set;
2. otherwise nothing: the row says "not known to Ferryway".

Verified on Portainer source (the documentation site refused automated reads, 403): field
`PublicURL` of `Endpoint` in `api/portainer.go` on branches `release/2.39` and `release/2.45`,
comment "URL or IP address where exposed containers will be reachable"; it is set at creation
and update (`api/http/handler/endpoints/endpoint_create.go` and `endpoint_update.go`). The update
handler's comment says it "defaults to URL if not specified"; that is not relied on, and what
`URL` holds for a local-socket or an agent environment was not verified for this design (it is
expected to be a socket path or the agent's address, neither meant for users). So `old_address` and `new_address` are nullable in the API and the web
never derives one. The specification's "old and new address" is met when the Public IP is set;
owner question 6 offers an address field on the node instead.

## Migration list and Overview card

**`/migrations`** (every role):

- Administrators: "Stacks you can migrate", the stack list with node and a **Migrate** link
  each; a stack with an open migration shows its state instead; a lost stack shows "node lost:
  use a full restore" with the restore link.
- "Open migrations" first: stack, from → to, state badge, since, and for pending confirmations the
  waiting days (warning badge from 7 days).
- "Past migrations": closed, returned, cancelled, rolled back; stack, from → to, outcome, date.
- Empty state: "No stack has been migrated yet."
- Table on wide screens; on a phone each migration is a card (see Phone).

**Overview card "Migrations"** (`OverviewCard id="migrations"`, icon `ArrowRightLeft`), shown only
when at least one migration is open (owner question 5), placed after the Nodes card:

- "Waiting for your confirmation" with one line per migration: stack, "{from} → {to}", "since
  {relative}", a warning badge "{days} days" from day 7, linked to `/migrations/:id`;
- "In progress": stack, state ("pre-copy 42%", "switching"), linked;
- "Needs attention": rolled back with prepared items, stopped on both nodes (danger badge);
- the card's footer link: "All migrations".

The Overview reads it from `GET /overview` (`migrations: { pending, running, attention }`,
assumed contract), one poll as today (30 s).

## Assumed API contract (to reconcile with the central design)

Paths under `/api/v1`. Names here are the web's expectations.

| Call | Purpose |
| --- | --- |
| `GET /migrations?stack_id=&open=` | `MigrationSummary[]`, newest first |
| `GET /migrations/targets?stack_id=` | `{ migratable: {ok, reason}, targets: MigrationTarget[] }` |
| `POST /migrations` `{stack_id, target_node_id}` | `{migration_id}`; starts the checks |
| `GET /migrations/{id}` | `MigrationDetail` |
| `GET /overview` | gains `migrations: {pending, running, attention}`: `[{id, stack_id, stack_name, from_node_name, to_node_name, state, since, waiting_days, percent}]` |
| `GET /stacks/{id}/claims` | each claim gains `migration_id` (null for restore claims) |
| `GET /stacks/{id}` | gains `migration: {id, state} \| null` (the open migration, for the header button and banner) |
| `GET /operations`, `GET /operations/{id}` | each row gains `migration_id` (parent and children) |
| Alerts | the 7-day reminder and the rollback alerts carry the link `/migrations/{id}` |
| `PATCH /migrations/{id}` `{choices: {macvlan_parents?, accepted?, images_ack?}}` | Saves the choices; the central runs the affected checks again |
| `POST /migrations/{id}/check` | Runs all checks again |
| `POST /migrations/{id}/precopy` | Starts (or repeats) the pre-copy |
| `POST /migrations/{id}/switch` `{name}` + step-up | Starts the switch; `409 checks_failed` with the new checks |
| `POST /migrations/{id}/cancel` | Before the switch only |
| `POST /migrations/{id}/confirm` `{name}` + step-up | Cleans up the old node, then closes |
| `POST /migrations/{id}/return` `{name}` + step-up | Back to the old node |
| `POST /migrations/{id}/start-origin` `{name}` + step-up | After `rollback_failed` |
| `POST /migrations/{id}/remove-prepared` `{name}` (+ step-up after a return) | Removes what the migration created on the arrival node |
| `POST /migrations/{id}/close` `{name}` + step-up | Close without cleaning up (old node lost) |
| `POST /migrations/{id}/retry` | `{migration_id}`: a new plan with the same target and choices |

`MigrationDetail` (fields the page reads):

```text
id, stack_id, stack_name, from_node_id, from_node_name, to_node_id, to_node_name
state: checking | ready | precopying | precopied | switch_checking | switching
     | rolling_back | rolled_back | rollback_failed | pending_confirmation
     | cleaning | returning | returned | closed | cancelled | failed
checks: [{id, level: red|yellow|green, key, params, changed}], checks_pending, checked_at
choices: {accepted: [check id], macvlan_parents: {network: iface}, images_ack: bool}
precopy: {copy_id, copy_time, hot: bool, finished_at} | null
steps: [{name, state, started_at, finished_at, message}]
children: [{id, type, state, node_id, progress: {percent, bytes}, failure_reason}]
stopped_at, switched_at, downtime_ms, max_downtime_minutes | null
failure_step, failure_reason
addresses: {old_address | null, new_address | null, ports: [{port, protocol}],
            macvlan: [{network, ip}]}
left: {node_id, node_name, containers: [], volumes: [{name, size}], binds: []} | null
prepared: {volumes: [], networks: [], images: []} | null      # on the arrival node
can: {cancel, precopy, switch, confirm, return, start_origin, remove_prepared, close, retry}
waiting_days | null, confirmed_by | null, confirmed_at | null
```

`can` is computed by the central: the web shows an action only when its flag is true and never
re-implements the rules (unlike `canCancel` in `lib/restores.ts`), so the two cannot drift. The
web still disables a flagged button until the typed name matches.

Error codes the web turns into text (`CODE_KEYS`, context `migration`): `migration_open`,
`stack_not_migratable`, `target_not_eligible`, `checks_failed`, `checks_stale`,
`warnings_not_accepted`, `macvlan_choice_missing`, `node_busy` (another long operation on one of
the nodes), `round_running`, `destination_change_running`, `recovery_hold`, `arrival_running`,
`arrival_unreachable`, `origin_unreachable`, `wrong_state`, `name_mismatch`. Each has an
`errors.migration*` text below, except `destination_change_running` and `recovery_hold`, which
reuse their existing keys.

Live updates: the WebSocket event `migration` with the id (specification: type and id only); the
page reloads the detail on it and also polls (2 s live, 10 s otherwise), like the restore pages.

Activity: parent operation types `migration.precopy`, `migration.switch`, `migration.cleanup`,
`migration.return`; child types `migration.copy.hot`, `migration.volume.create`,
`migration.network.create`, `migration.data`, `migration.images.save`, `migration.images.load`,
`migration.stack.create`, `migration.stack.check`, `stack.stop`, `stack.start`,
`stack.restart_policy`, `migration.stack.remove`. Operation rows carry `migration_id`.

## Texts (en, it)

Namespace `migration` in both catalogs, plus `nav.migration`, `overview.migrations.*`,
`activity.types.*` entries and `errors.migration*`. Placeholders: `{stack}`, `{from}`, `{to}`,
`{date}`, `{duration}`, `{port}`, `{network}`, `{parent}`, `{iface}`, `{days}`, `{size}`, `{n}`.
The catalog test rules apply (same placeholders, no empty text, every key in both). The list is
the content; the implementation may split or join keys.

| Key | en | it |
| --- | --- | --- |
| `nav.migration` | Migration | Migrazione |
| `migration.title` | Migration | Migrazione |
| `migration.intro` | Move a whole stack to another node, with its data. It never runs on two nodes at once. | Sposta uno stack intero su un altro nodo, con i suoi dati. Non gira mai su due nodi insieme. |
| `migration.pageTitle` | Migration: {stack} | Migrazione: {stack} |
| `migration.fromTo` | from {from} to {to} | da {from} a {to} |
| `migration.steps.target` | Arrival node | Nodo di arrivo |
| `migration.steps.checks` | Checks | Controlli |
| `migration.steps.precopy` | Pre-copy | Precopia |
| `migration.steps.switch` | Switch | Passaggio |
| `migration.steps.confirm` | Confirmation | Conferma |
| `migration.states.checking` | Checking | Controlli in corso |
| `migration.states.ready` | Ready for the pre-copy | Pronta per la precopia |
| `migration.states.precopying` | Pre-copy running | Precopia in corso |
| `migration.states.precopied` | Ready for the switch | Pronta per il passaggio |
| `migration.states.switch_checking` | Checking before the switch | Controlli prima del passaggio |
| `migration.states.switching` | Switching | Passaggio in corso |
| `migration.states.rolling_back` | Undoing the switch | Annullamento del passaggio |
| `migration.states.rolled_back` | Switch undone | Passaggio annullato |
| `migration.states.rollback_failed` | Stopped on both nodes | Fermo su entrambi i nodi |
| `migration.states.pending_confirmation` | Waiting for your confirmation | In attesa della tua conferma |
| `migration.states.cleaning` | Cleaning up the old node | Pulizia del vecchio nodo |
| `migration.states.returning` | Going back to the old node | Ritorno al vecchio nodo |
| `migration.states.returned` | Back on the old node | Tornato sul vecchio nodo |
| `migration.states.closed` | Completed | Completata |
| `migration.states.cancelled` | Cancelled | Annullata |
| `migration.states.failed` | Failed | Non riuscita |
| `migration.stackAction` | Migrate to another node | Migra su un altro nodo |
| `migration.stackActionDisabled.open` | A migration of this stack is already open. | È già aperta una migrazione di questo stack. |
| `migration.stackActionDisabled.missing` | The node of this stack is lost: use a full restore on another node. | Il nodo di questo stack è perso: usa un ripristino completo su un altro nodo. |
| `migration.notMigratable.no_portainer` | This stack's node is not in a registered Portainer. Migration works only between nodes in a Portainer. | Il nodo di questo stack non è in un Portainer registrato. La migrazione funziona solo tra nodi in un Portainer. |
| `migration.notMigratable.no_definition` | Ferryway has no saved definition of this stack yet. Read it from the stack page first. | Ferryway non ha ancora una definizione salvata di questo stack. Leggila prima dalla pagina dello stack. |
| `migration.banner.running` | A migration of this stack to node {to} is in progress. | È in corso una migrazione di questo stack verso il nodo {to}. |
| `migration.banner.pending` | This stack moved to node {to} on {date}. Its old copy is still stopped on node {from}. | Questo stack è passato al nodo {to} il {date}. La sua vecchia copia è ancora ferma sul nodo {from}. |
| `migration.banner.pendingLong` | This stack moved to node {to} {days} days ago. Confirm and clean up node {from}, or go back. | Questo stack è passato al nodo {to} da {days} giorni. Conferma e pulisci il nodo {from}, oppure torna indietro. |
| `migration.banner.attention` | The last migration of this stack needs attention. | L'ultima migrazione di questo stack richiede attenzione. |
| `migration.open` | Open the migration | Apri la migrazione |
| `migration.target.intro` | Choose the node that receives {stack}. Choosing a node only runs the checks: nothing changes yet. | Scegli il nodo che riceve {stack}. Scegliere un nodo avvia solo i controlli: per ora non cambia niente. |
| `migration.target.none` | No other node can receive this stack. | Nessun altro nodo può ricevere questo stack. |
| `migration.target.reasons.not_connected` | Not connected | Non collegato |
| `migration.target.reasons.no_portainer` | Not in a registered Portainer | Non è in un Portainer registrato |
| `migration.target.reasons.revoked` | Revoked | Revocato |
| `migration.target.reasons.agent_too_old` | Agent too old for migrations | Agente troppo vecchio per le migrazioni |
| `migration.target.reasons.architecture` | Different processor type ({arch}) | Processore di tipo diverso ({arch}) |
| `migration.target.submit` | Check this node | Controlla questo nodo |
| `migration.checking` | Checking the two nodes… | Controllo dei due nodi… |
| `migration.checkLevels.red` | Blocking | Bloccante |
| `migration.checkLevels.yellow` | Needs confirmation | Da confermare |
| `migration.checkLevels.green` | OK | OK |
| `migration.checks.nodes_red` | Node {node} is not reachable or not in a registered Portainer. Bring it back, then check again. | Il nodo {node} non è raggiungibile o non è in un Portainer registrato. Rimettilo in funzione, poi ripeti i controlli. |
| `migration.checks.ports_red` | Port {ports} is already taken on {to}. Free it or choose another node. | La porta {ports} è già occupata su {to}. Liberala o scegli un altro nodo. |
| `migration.checks.ports_green` | The published ports are free on {to}. | Le porte pubblicate sono libere su {to}. |
| `migration.checks.networks_red` | Network {network} already exists on {to} with different settings ({fields}). Remove or rename it on {to}. | La rete {network} esiste già su {to} con impostazioni diverse ({fields}). Rimuovila o rinominala su {to}. |
| `migration.checks.networks_green` | Networks to create on {to}: {networks}. | Reti da creare su {to}: {networks}. |
| `migration.checks.networks_same` | Network {network} already exists on {to} with the same settings and is reused. | La rete {network} esiste già su {to} con le stesse impostazioni e viene riusata. |
| `migration.checks.macvlan_red` | Network {network} uses interface {parent}, which does not exist on {to}. Choose the interface to use. | La rete {network} usa l'interfaccia {parent}, che su {to} non esiste. Scegli quale interfaccia usare. |
| `migration.checks.macvlan_none` | No interface on {to} can carry network {network}. | Nessuna interfaccia di {to} può portare la rete {network}. |
| `migration.checks.macvlan_green` | Network {network} uses {iface} on {to}. | La rete {network} usa {iface} su {to}. |
| `migration.checks.macvlan_chosen` | Network {network} uses {iface} on {to} instead of {parent}. | La rete {network} usa {iface} su {to} al posto di {parent}. |
| `migration.checks.addresses_kept` | The containers keep their addresses {ips}. | I container tengono i loro indirizzi {ips}. |
| `migration.checks.images_red` | Image {image} cannot be downloaded on {to} and cannot be copied. Push it to a registry the node can reach. | L'immagine {image} non si può scaricare su {to} e non si riesce a copiarla. Caricala in un registro raggiungibile dal nodo. |
| `migration.checks.architecture_red` | {from} is {archFrom} and {to} is {archTo}: the images may not run. Choose a node of the same type. | {from} è {archFrom} e {to} è {archTo}: le immagini potrebbero non funzionare. Scegli un nodo dello stesso tipo. |
| `migration.checks.disk_red` | {to} has {free} free; the data needs {size} plus a margin of {margin}. Free space or choose another node. | {to} ha {free} liberi; i dati richiedono {size} più un margine di {margin}. Libera spazio o scegli un altro nodo. |
| `migration.checks.disk_green` | {to} has enough free space ({free} for {size}). | {to} ha spazio sufficiente ({free} per {size}). |
| `migration.checks.disk_unknown` | {to} could not report its free space. The copy fails if the disk fills up. | {to} non ha comunicato lo spazio libero. La copia si interrompe se il disco si riempie. |
| `migration.checks.names_red` | {to} already has items with the same names: {names}. Remove or rename them on {to}. | {to} ha già elementi con lo stesso nome: {names}. Rimuovili o rinominali su {to}. |
| `migration.checks.binds_red` | These folders already exist on {to} and are not empty: {paths}. Empty or move them on {to}. | Queste cartelle esistono già su {to} e non sono vuote: {paths}. Svuotale o spostale su {to}. |
| `migration.checks.binds_green` | Folders to create on {to}: {paths}. | Cartelle da creare su {to}: {paths}. |
| `migration.checks.local_images` | These images were built locally: they are saved in the stack's repository and loaded on {to}. | Queste immagini sono costruite in locale: vengono salvate nel repository dello stack e caricate su {to}. |
| `migration.checks.database_cold` | The stack has a database, so no hot copy is made. The pre-copy uses the last cold copy, of {date}. The switch copies every change since then while the stack is stopped. | Lo stack ha un database, quindi non si fanno copie a caldo. La precopia usa l'ultima copia a freddo, del {date}. Il passaggio copia tutte le modifiche successive a stack fermo. |
| `migration.checks.no_cold_copy` | The stack has a database and no cold copy: the whole data ({size}) is copied during the switch, while the stack is stopped. | Lo stack ha un database e nessuna copia a freddo: tutti i dati ({size}) si copiano durante il passaggio, a stack fermo. |
| `migration.checks.definition_docker` | The saved definition was read from Docker: settings Docker does not show are not carried over. | La definizione salvata è stata letta da Docker: le impostazioni che Docker non mostra non vengono riportate. |
| `migration.checks.copy_recent` | The copy of {date} is used for the pre-copy. | Per la precopia si usa la copia del {date}. |
| `migration.checks.copy_hot` | The last copy is older than 24 hours: a new hot copy is made, the stack keeps running. | L'ultima copia ha più di 24 ore: se ne fa una nuova a caldo, lo stack resta acceso. |
| `migration.checks.changed` | Changed | Cambiato |
| `migration.accept` | I accept | Accetto |
| `migration.imagesAck` | Copy these images to {to} | Copia queste immagini su {to} |
| `migration.macvlanLabel` | Interface on {to} for network {network} (was {parent}) | Interfaccia su {to} per la rete {network} (era {parent}) |
| `migration.macvlanPlaceholder` | Choose an interface | Scegli un'interfaccia |
| `migration.checkAgain` | Check again | Ripeti i controlli |
| `migration.stale` | The checks are more than 30 minutes old. Check again. | I controlli hanno più di 30 minuti. Ripetili. |
| `migration.blockedBy.red` | Solve the blocking checks first. | Prima risolvi i controlli bloccanti. |
| `migration.blockedBy.yellow` | Accept every warning first. | Prima accetta ogni avviso. |
| `migration.precopy.start` | Start the pre-copy | Avvia la precopia |
| `migration.precopy.confirm` | The stack keeps running on {from}. Volumes and networks are created on {to} and filled from the copy of {date}. Images are copied if needed. | Lo stack resta acceso su {from}. Volumi e reti vengono creati su {to} e riempiti dalla copia del {date}. Le immagini si copiano se serve. |
| `migration.precopy.running` | The stack keeps running on {from} during the pre-copy. | Durante la precopia lo stack resta acceso su {from}. |
| `migration.precopy.cancel` | Cancel the pre-copy | Annulla la precopia |
| `migration.precopy.again` | Pre-copy again | Rifai la precopia |
| `migration.precopy.failed` | The pre-copy failed: {reason}. The stack still runs on {from}. | La precopia non è riuscita: {reason}. Lo stack è ancora acceso su {from}. |
| `migration.prepared.title` | Prepared on {to} | Preparato su {to} |
| `migration.prepared.help` | These volumes, networks and images were created on {to} and kept for a faster next attempt. | Questi volumi, reti e immagini sono stati creati su {to} e tenuti per un nuovo tentativo più veloce. |
| `migration.prepared.remove` | Remove what was prepared on {to} | Rimuovi quanto preparato su {to} |
| `migration.switch.changedAlert` | Something changed on {to} since the checks: the switch cannot start. | Qualcosa è cambiato su {to} dopo i controlli: il passaggio non può partire. |
| `migration.switch.summaryTitle` | What happens now | Cosa succede adesso |
| `migration.summary.stop` | The stack on node {from} is stopped and its restart policy is set to "no", so a restart of the node does not start it again. | Lo stack sul nodo {from} viene fermato e la sua politica di riavvio messa su «no», così un riavvio del nodo non lo riaccende. |
| `migration.summary.finalCopy` | The last changes are copied while the stack is stopped. | Le ultime modifiche si copiano a stack fermo. |
| `migration.summary.finalCopyOld` | The pre-copy is from {date}: every change since then is copied now, so the stop is longer. | La precopia è del {date}: ora si copiano tutte le modifiche successive, quindi il fermo è più lungo. |
| `migration.summary.restore` | The volumes on {to} receive only the parts that changed. | I volumi su {to} ricevono solo le parti cambiate. |
| `migration.summary.create` | The stack is created on {to} through Portainer, from the saved definition. | Lo stack viene creato su {to} tramite Portainer, dalla definizione salvata. |
| `migration.summary.createMacvlan` | Network {network} uses interface {iface}. | La rete {network} usa l'interfaccia {iface}. |
| `migration.summary.health` | Ferryway checks that the stack on {to} is healthy. | Ferryway controlla che lo stack su {to} sia sano. |
| `migration.summary.catalog` | The stack moves to node {to} in Ferryway: rounds and history follow it, in the same repository. | In Ferryway lo stack passa al nodo {to}: giri e storico lo seguono, nello stesso repository. |
| `migration.summary.keepOld` | Nothing is deleted from {from}: the old stack stays stopped until you confirm. | Da {from} non si cancella niente: il vecchio stack resta fermo finché non confermi. |
| `migration.summary.rollback` | If a step fails before the stack moves, Ferryway removes the stack created on {to} and starts it again on {from}. | Se un passo non riesce prima che lo stack passi, Ferryway toglie lo stack creato su {to} e lo riavvia su {from}. |
| `migration.summary.maxDowntime` | If the stop lasts more than {minutes} minutes, the switch is undone. | Se il fermo dura più di {minutes} minuti, il passaggio viene annullato. |
| `migration.switch.typeName` | Type {stack} to confirm | Scrivi {stack} per confermare |
| `migration.switch.start` | Switch to {to} | Passa a {to} |
| `migration.switch.stepUp` | Stop {stack} on {from} and start it on {to} | Ferma {stack} su {from} e avvialo su {to} |
| `migration.switch.stoppedFor` | Stack stopped for {duration} | Stack fermo da {duration} |
| `migration.switch.steps.stop` | Stop on the old node | Fermo sul vecchio nodo |
| `migration.switch.steps.final_copy` | Final cold copy | Copia finale a freddo |
| `migration.switch.steps.restore` | Write on the new node | Scrittura sul nuovo nodo |
| `migration.switch.steps.create` | Create in Portainer | Creazione in Portainer |
| `migration.switch.steps.health` | Health check | Controllo di salute |
| `migration.switch.steps.catalog` | Move in the catalog | Passaggio nel catalogo |
| `migration.switch.steps.reminder` | Reverse-proxy reminder | Promemoria per il reverse proxy |
| `migration.rollback.running` | Step "{step}" failed: {reason}. Ferryway is removing the stack from {to} and starting it again on {from}. | Il passo «{step}» non è riuscito: {reason}. Ferryway sta togliendo lo stack da {to} e lo riavvia su {from}. |
| `migration.rollback.done` | The switch failed and was undone: the stack runs again on {from}. | Il passaggio non è riuscito ed è stato annullato: lo stack è di nuovo acceso su {from}. |
| `migration.rollback.failed` | The switch failed and the stack could not be started again on {from}. It is stopped on both nodes. | Il passaggio non è riuscito e lo stack non è ripartito su {from}. È fermo su entrambi i nodi. |
| `migration.rollback.startOrigin` | Start the stack on {from} | Avvia lo stack su {from} |
| `migration.rollback.waitArrival` | Waiting for node {to} to answer, so that the stack never runs on two nodes. | In attesa che il nodo {to} risponda, perché lo stack non giri mai su due nodi. |
| `migration.retry` | Try again | Riprova |
| `migration.cancel` | Cancel the migration | Annulla la migrazione |
| `migration.result.success` | {stack} now runs on {to}. | {stack} ora gira su {to}. |
| `migration.result.downtime` | Stopped for {duration}. | Fermo per {duration}. |
| `migration.result.rounds` | Rounds continue on {to} with the same repository and history. | I giri continuano su {to} con lo stesso repository e lo stesso storico. |
| `migration.proxy.title` | Reverse proxy | Reverse proxy |
| `migration.proxy.columns.old` | Old | Vecchio |
| `migration.proxy.columns.new` | New | Nuovo |
| `migration.proxy.rows.node` | Node | Nodo |
| `migration.proxy.rows.address` | Address | Indirizzo |
| `migration.proxy.rows.ports` | Ports | Porte |
| `migration.proxy.samePorts` | same ports | stesse porte |
| `migration.proxy.unknown` | not known to Ferryway | non noto a Ferryway |
| `migration.proxy.reminder` | If a reverse proxy or a DNS record points at {old}, point it at {new}. | Se un reverse proxy o un record DNS punta a {old}, fallo puntare a {new}. |
| `migration.proxy.reminderNodes` | If a reverse proxy pointed at node {from}, point it at node {to}. | Se un reverse proxy puntava al nodo {from}, fallo puntare al nodo {to}. |
| `migration.proxy.macvlan` | This stack has its own addresses on a macvlan network ({ips}): they moved with it, the reverse proxy needs no change. | Questo stack ha indirizzi propri su una rete macvlan ({ips}): si sono spostati con lui, il reverse proxy non va toccato. |
| `migration.proxy.noPorts` | This stack publishes no port: nothing to change in a reverse proxy. | Questo stack non pubblica porte: niente da cambiare nel reverse proxy. |
| `migration.proxy.addressHelp` | The address is the Public IP of the node's Portainer environment. | L'indirizzo è il Public IP dell'ambiente Portainer del nodo. |
| `migration.old.title` | The old stack on {from} | Il vecchio stack su {from} |
| `migration.old.help` | Stopped, restart policy "no", containers and volumes kept. | Fermo, politica di riavvio «no», container e volumi conservati. |
| `migration.waiting` | Waiting for confirmation since {date} | In attesa di conferma dal {date} |
| `migration.waitingLong` | The old stack has been kept for {days} days. Confirm when the new one works, or go back. | Il vecchio stack è conservato da {days} giorni. Conferma quando il nuovo funziona, oppure torna indietro. |
| `migration.confirm.action` | Confirm and clean up {from} | Conferma e pulisci {from} |
| `migration.confirm.intro` | These items are deleted from {from}. This cannot be undone. | Questi elementi vengono eliminati da {from}. Non si può tornare indietro. |
| `migration.confirm.binds` | Bind folders are kept: remove them by hand when you no longer need them. | Le cartelle in bind restano: rimuovile a mano quando non servono più. |
| `migration.confirm.stepUp` | Delete the old copy of {stack} on {from} | Elimina la vecchia copia di {stack} su {from} |
| `migration.back.action` | Back to {from} | Torna a {from} |
| `migration.back.intro` | The stack is stopped on {to} and started again on {from}, with its data as it was at the switch ({date}). Everything written on {to} since then is lost. | Lo stack viene fermato su {to} e riavviato su {from}, con i dati com'erano al passaggio ({date}). Tutto ciò che è stato scritto su {to} da allora va perso. |
| `migration.back.stepUp` | Stop {stack} on {to} and start it again on {from} | Ferma {stack} su {to} e riavvialo su {from} |
| `migration.back.left` | Left on {to} | Rimasto su {to} |
| `migration.back.remove` | Remove what was left on {to} | Rimuovi quanto rimasto su {to} |
| `migration.close.action` | Close without cleaning up | Chiudi senza pulire |
| `migration.close.intro` | Node {from} cannot be reached. The migration is closed and what is left on {from} is not touched: remove it by hand if the node comes back. | Il nodo {from} non è raggiungibile. La migrazione si chiude e ciò che resta su {from} non viene toccato: rimuovilo a mano se il nodo torna. |
| `migration.typedMismatch` | The name does not match {stack}. | Il nome non corrisponde a {stack}. |
| `migration.list.migrate` | Migrate | Migra |
| `migration.list.pickStack` | Stacks you can migrate | Stack che puoi migrare |
| `migration.list.open` | Open migrations | Migrazioni aperte |
| `migration.list.past` | Past migrations | Migrazioni passate |
| `migration.list.empty` | No stack has been migrated yet. | Nessuno stack è ancora stato migrato. |
| `migration.list.nodeLost` | Node lost: use a full restore | Nodo perso: usa un ripristino completo |
| `migration.list.columns.stack` | Stack | Stack |
| `migration.list.columns.route` | From → to | Da → a |
| `migration.list.columns.state` | State | Stato |
| `migration.list.columns.since` | Since | Da quando |
| `migration.list.days` | {days} days | {days} giorni |
| `migration.observerNote` | Only administrators start or confirm migrations. | Solo gli amministratori avviano o confermano le migrazioni. |
| `migration.links.open` | Open the migration | Apri la migrazione |
| `migration.links.migration` | Migration | Migrazione |
| `migration.children.title` | Operations on the nodes | Operazioni sui nodi |
| `migration.childTypes.*` | Hot copy; Volume creation; Network creation; Data copy; Images saved; Images loaded; Stack creation; Health check; Stack stop; Stack start; Restart policy; Stack removal | Copia a caldo; Creazione dei volumi; Creazione delle reti; Copia dei dati; Immagini salvate; Immagini caricate; Creazione dello stack; Controllo di salute; Fermo dello stack; Avvio dello stack; Politica di riavvio; Rimozione dello stack |
| `activity.types.migration_*` | Migration: pre-copy; Migration: switch; Migration: clean-up; Migration: back to the old node | Migrazione: precopia; Migrazione: passaggio; Migrazione: pulizia; Migrazione: ritorno al vecchio nodo |
| `overview.migrations.title` | Migrations | Migrazioni |
| `overview.migrations.pending` | Waiting for your confirmation | In attesa della tua conferma |
| `overview.migrations.running` | In progress | In corso |
| `overview.migrations.attention` | Needs attention | Richiede attenzione |
| `overview.migrations.since` | since {relative} | da {relative} |
| `overview.migrations.all` | All migrations | Tutte le migrazioni |
| `errors.migrationOpen` | A migration of this stack is already open. Open it from the stack page. | È già aperta una migrazione di questo stack. Aprila dalla pagina dello stack. |
| `errors.migrationChecksFailed` | The checks found a blocking problem. Read the list, solve it and check again. | I controlli hanno trovato un problema bloccante. Leggi l'elenco, risolvilo e ripeti i controlli. |
| `errors.migrationChecksStale` | The checks are too old. Check again, then retry. | I controlli sono troppo vecchi. Ripetili, poi riprova. |
| `errors.migrationNodeBusy` | One of the two nodes is busy with another long operation. Try again when it ends (see Activity). | Uno dei due nodi è occupato in un'altra operazione lunga. Riprova quando finisce (vedi Attività). |
| `errors.migrationRoundRunning` | A round is running on one of the two nodes. Try again when it ends. | Su uno dei due nodi è in corso un giro. Riprova quando finisce. |
| `errors.migrationOriginUnreachable` | The old node cannot be reached. Bring it back, or close the migration without cleaning up. | Il vecchio nodo non è raggiungibile. Rimettilo in funzione, oppure chiudi la migrazione senza pulire. |
| `errors.migrationNotMigratable` | This stack cannot be migrated. The stack page says why. | Questo stack non si può migrare. La pagina dello stack dice perché. |
| `errors.migrationTargetNotEligible` | This node cannot receive the stack any more. Choose the node again. | Questo nodo non può più ricevere lo stack. Scegli di nuovo il nodo. |
| `errors.migrationWarningsNotAccepted` | A warning is not accepted yet. Accept it in the list, then retry. | Un avviso non è ancora accettato. Accettalo nell'elenco, poi riprova. |
| `errors.migrationMacvlanChoice` | Choose the interface for each macvlan network first. | Prima scegli l'interfaccia per ogni rete macvlan. |
| `errors.migrationArrivalRunning` | The stack is running on the new node: it cannot start on the old one too. | Lo stack è acceso sul nuovo nodo: non può partire anche sul vecchio. |
| `errors.migrationArrivalUnreachable` | The new node does not answer, so Ferryway cannot be sure the stack is stopped there. Try again when it answers. | Il nuovo nodo non risponde, quindi Ferryway non può essere sicuro che lì lo stack sia fermo. Riprova quando risponde. |
| `errors.migrationNameMismatch` | The typed name does not match the stack. | Il nome scritto non corrisponde allo stack. |
| `errors.migrationWrongState` | The migration changed in the meantime. The page now shows its current state. | Nel frattempo la migrazione è cambiata. La pagina ora mostra il suo stato attuale. |

Failure reasons (`migration.failures.<code>`) follow the codes the central design fixes; the web
adds a text per code with what happened and what to do, and an `other` text with the code.

## Accessibility

- Every state is icon plus text; badges keep their text in both themes; check levels have
  screen-reader text; red/yellow/green rows are also ordered and labelled, not colour-coded only.
- Step indicator: an `<ol>` with `aria-current="step"`; the page `<h1>` names the stack; each step
  has an `<h2>`. When the state moves to another step (polling), focus is **not** moved (the user
  may be reading or typing); a polite `role="status"` region announces "Pre-copy finished: ready
  for the switch" and similar step changes only. Percent and the downtime counter are not
  announced on every tick.
- Progress bars: `role="progressbar"` with `aria-valuenow`, `aria-valuemin`, `aria-valuemax` and
  `aria-label` naming the volume; the percent is also visible text.
- Disabled buttons keep a visible reason linked with `aria-describedby` (never a tooltip only).
- The macvlan picker is a native `<select>` with a `<label>`; radio cards of step 1 are native
  radios inside labels (restore pattern), the disabled reason is inside the label.
- Typed-name inputs: `autocomplete="off"`, `spellcheck="false"`, error text linked to the field.
- Dialogs: `UiDialog`, built on the reka-ui Dialog (which provides the focus trap, Escape and
  focus return to the opener). The step-up dialog states the action in its summary.
- Addresses and ports in monospace with a copy button that announces "Copied".
- Contrast: the existing tokens (`text-danger-ink`, `text-warning-ink`, `text-success-ink`) in
  both themes; no new colours.
- Reduced motion: no new animation; spinners and progress bars use `motion-reduce:animate-none`
  / `motion-reduce:transition-none`, as the existing spinner and drawer do.

## Phone layout

The specification: from a phone the state is consulted; wizards are designed for the large
screen. So:

- `/migrations`, the Overview card, the banner, the pre-copy and switch progress, the result
  with the reverse-proxy reminder and the pending-confirmation page are fully readable at 360 px:
  one column, tables become cards (stack, from → to, state, since), long names and addresses
  wrap (`break-all` on names, monospace addresses on their own line), no horizontal scroll.
- The reminder's three-column table becomes two stacked blocks, "Old" and "New", each with node,
  address and ports.
- The wizard steps work on a phone too (no blocking, owner question 13): the step indicator
  shows only "Step {n} of 5: {name}"; checks are one column; buttons are full width and stacked,
  the danger action last, so that a thumb does not hit it by mistake.
- Touch targets at least 44 px for the actions, ticks and the picker.

## Tests

### Vitest (`./dev web-test`)

- `lib/migrations.ts`: `phaseOf` (state to wizard step), `checksStale` (30 min), `readiness`
  (red, unaccepted yellow, missing macvlan choice, images not acknowledged, stale), `summaryLines`
  (database, old pre-copy, macvlan, maximum downtime), `reminderLines` (both addresses, one or
  both unknown, macvlan only, macvlan plus ports, no ports).
- `MigrationTargetView`: disabled nodes with reasons, no node, an open migration redirects to its
  link, create posts and navigates.
- `MigrationView` with fixtures for every state: the right step and actions per state, actions
  driven by `can` only, typed name gating, step-up called with the summary, the macvlan picker
  saving the choice and showing no preselection, the local-image tick, a red that appears at the
  switch (`409 checks_failed`) showing the new list, `rollback_failed` with the start button
  disabled while the arrival node does not answer, the observer seeing no action.
- Stack page: header button states, banner per state; `StackRestores` no longer lists claims with
  a `migration_id`.
- Overview: the card hidden with nothing open, the 7-day badge, links.
- Activity: `KNOWN_TYPES` and the child types extended in `lib/activity.ts`, `typeKey` naming
  them, `STEP_NAMES` (or a migration list next to it) for the switch steps; the "Open the
  migration" link on rows and on the operation page.
- Navigation: `NAV` has the entry; `visibleNav` shows it to every role (the list page is for
  every role).
- Catalog tests (`i18n.test.ts`, `i18n-completeness.test.ts`): new code lists checked code by
  code: check ids and outcomes, states, failure reasons, error codes (`CODE_KEYS`), operation and
  child types, switch step names. `ErrorContext` gets `migration`.

### Browser test (`./dev e2e-ui`)

The e2e-ui fixture has one node and a local Portainer environment; a migration needs a second
node. Additions:

1. `tests/e2e/run.py` `test_ui` starts a second engine (`fwe2e.Engine`, label `ui-b`, names under
   the run's project prefix, removed at the end) with a Portainer agent in it, and adds it to the
   test's Portainer as an agent environment (`fwportainer.add_agent_environment`, as
   `stage4.py` does for `node2` in `./dev e2e`). `fwe2e.py run-agent` takes an optional engine
   label so the spec can enrol `node-example-ui-b` there with the pasted command; the central
   links it to that environment by engine ID (stage 4).
2. The spec opens `/stacks/{app}/migrate`, sees `node-example-ui-b` eligible, and clicks **Check
   this node**: a real plan with the central's real checks. `/migrations/{id}` shows the check
   list (whatever its levels) with texts in both languages. The pre-copy is never started; the
   plan is cancelled after the walks, like the restore plan. The second engine adds a few minutes
   to `./dev e2e-ui`; if that is too slow the fallback is a Vitest-only check of these pages and
   the walk of `/stacks/{app}/migrate` alone (no eligible node, every reason shown).
3. The walk list (it is written by hand in `ui.spec.ts`, no test compares it with the router)
   gets `/migrations`, `/stacks/{app}/migrate` and `/migrations/{id}`, in English and Italian.
4. Navigation: the Work menu has "Migration" / "Migrazione" and opens the list page.

As built: points 3 and 4, and `/stacks/{app}/migrate` with the only node of the fixture (no node
to receive the stack). The second engine of points 1 and 2 is not there: `/migrations/{id}` is
opened in every state of `web/e2e/migration-mock.ts`, its one request answered in the browser, so
the walk sees states a plan with checks alone would never reach. The examples follow the web's
`MigrationDetail` type; no test compares them with an answer of the real central.

The real migration (pre-copy, switch, rollback, return, macvlan, local image, the phase 2 proofs)
is proved in `./dev e2e` with nodes in Portainer agent environments, in the central and agent
designs; the browser test checks pages and texts, not the data path.

## Owner questions (defaults adopted)

1. Passaggio: parte solo a mano, quando l'utente preme «Passa a {nodo}» dopo la precopia. Default:
   manuale (l'utente sceglie il momento del fermo); nessun passaggio automatico a fine precopia.
2. 2FA: chiesta al passaggio (con il nome dello stack), non all'avvio della precopia, che non
   tocca il vecchio nodo e crea sul nuovo solo cose che i controlli hanno trovato assenti.
   Default: precopia con una conferma semplice.
3. «Conferma e pulisci il vecchio nodo»: nome dello stack più codice 2FA. Default: sì (cancella
   dati).
4. Voce di menu «Migrazione» nel gruppo Lavoro, dopo Ripristino: il registro (11 e 16 dic) elenca
   i gruppi senza Migrazione. Default: aggiunta, come pagina «Migrazione» della tabella pagine.
5. Scheda «Migrazioni» nella Panoramica: visibile solo se c'è almeno una migrazione aperta.
   Default: sì.
6. Indirizzo nel promemoria del reverse proxy: il catalogo non ha l'indirizzo dei nodi. Default:
   il Public IP dell'ambiente Portainer; se manca, «non noto a Ferryway» e il nome del nodo.
   Alternativa: un campo «indirizzo» sul nodo.
7. Annullare prima del passaggio: volumi, reti e immagini creati sul nodo d'arrivo restano (per
   ritentare più in fretta), con un tasto «Rimuovi quanto preparato» (nome dello stack). Default:
   restano.
8. Vecchio nodo perso mentre la migrazione aspetta la conferma: «Chiudi senza pulire» (nome +
   2FA, nel registro), solo se il nodo è revocato, eliminato o irraggiungibile da più di un giorno.
   Default: sì.
9. Controlli gialli aggiunti (le specifiche elencano solo i rossi): immagini locali (deciso: avviso
   prima di partire), database con copia a freddo vecchia, database senza copia a freddo, spazio
   libero non misurabile, definizione letta da Docker. Default: questi cinque, ognuno da accettare.
10. Spazio libero non misurabile sul nodo d'arrivo: giallo da accettare, non rosso. Default:
    giallo.
11. «Torna al vecchio nodo»: lo stack sul nuovo nodo resta fermo e intatto, poi si rimuove con un
    tasto (nome + 2FA); i dati scritti dopo il passaggio non tornano indietro (come dicono le
    specifiche). Default: sì, nessuna copia all'indietro.
12. Promemoria dopo 7 giorni: un avviso, che resta aperto fino a conferma o ritorno, più il badge
    «{n} giorni» nella Panoramica e nell'elenco. Default: un solo avviso, senza ripetizioni.
13. Da telefono la procedura guidata funziona (nessun blocco), con i pulsanti pericolosi in fondo.
    Default: utilizzabile.
14. Precopia più vecchia di 24 ore al momento del passaggio: si propone «Rifai la precopia», senza
    obbligo. Default: facoltativa.
15. Macvlan con interfaccia diversa: nessuna scelta preselezionata, anche se c'è un solo candidato.
    Default: nessuna preselezione.
16. Pulizia del vecchio nodo: le cartelle in bind non vengono cancellate (solo elencate, da
    rimuovere a mano); si eliminano stack in Portainer, container e volumi. Default: bind
    conservati.
17. Pulsante «Migra su un altro nodo» nell'intestazione della pagina dello stack (non nella scheda
    Backup come il ripristino). Default: intestazione.

## Open technical points

- The API contract above is the web's expectation; names, states and codes are aligned with the
  central design at the integration.
- Whether the central applies the stack's maximum downtime (stage 6, 30 min default) to the
  switch: the summary line shows it only when the detail carries `max_downtime_minutes`.
- The WebSocket event name for migrations (`migration`) is to be added to the event list.
- The access-denied page for observers on admin routes comes with the branding branch; until it
  is merged the router guard's redirect applies to `/stacks/:id/migrate` too.
