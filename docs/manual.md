# User manual

How to use Ferryway once the central is installed: accounts, roles, two-factor sign-in, the audit
log, nodes and, as they arrive, stacks, standalone containers, backups and restore. To install the
central and connect nodes, see the [installation guide](install.md).

> **Status legend.** Ferryway is in early development and not ready for production data.
>
> - **Built**: implemented and tested.
> - **In progress**: designed and being implemented; the description follows the design and may
>   still change in details.
> - **Planned**: described in the specification, not implemented yet.
>
> A section without its own mark is built.

Examples use invented names (`node-example`, `example.test`).

## The interface

The menu has **Overview**, **Nodes**, **Stacks** (in progress), **Users**, **Audit log**
(administrators only) and **Settings**. The interface is in English and Italian; each user picks their own language. Light
and dark themes are available. States are always shown with text and an icon, never by colour
alone.

The **Overview** is the first page after sign-in, for every role. It refreshes every 30 seconds
and shows what needs attention, each card with a link to the page that handles it:

- **Last backup round**: the round, its outcome and when it ended (a round missed while the
  central was off shows as skipped, with the reason). "No round has run yet" before the first.
- **Unreachable nodes**: each node whose channel is closed or silent, and when it was last heard
  from (or "Never connected").
- **Open alerts**: the number of open alerts by severity.
- **Space on the destinations**: used and free space as last measured, or "Space not reported".
- **Repository maintenance**: repositories to verify, not checked for 14 days, whose last prune
  failed, and unknown copies to review.
- **Stacks without a recent copy**: a stack in an enabled round is listed when its newest complete
  copy is not newer than one hour before the round's last planned run (while a round runs, the
  previous run counts). After a round is enabled again or its time changes, and until it runs,
  the time before its newest planned time counts. A stack never backed up shows "No copy yet".
  Stacks in no enabled round are listed apart, collapsed: they are not backed up automatically.
  Stacks the node no longer reports are left out. A copy's time is the node's, checked against
  the central's clock: when the node's clock is far off, the time the backup started on the
  central is shown instead.

When a card has nothing to report it says what is fine ("Every node is reachable").

## Signing in

1. Enter your username and password.
2. Enter the 6-digit code from your authenticator app, or choose **Use a recovery code instead**.

- At your first sign-in (a new account, or after an administrator reset your two-factor sign-in)
  Ferryway asks you to set up two-factor sign-in, then shows your recovery codes.
- After 5 failed attempts in a row (wrong password, wrong sign-in code or wrong confirmation code)
  the account is locked for 5 minutes. Too many failed sign-ins in a short time from one address,
  or on the whole central, are also refused for a while.
- A session ends after 30 minutes without activity, and in any case 12 hours after sign-in.
  Pages that refresh themselves (such as Nodes) do not keep a session alive. **Sign out** ends the
  session at once.

## Users and roles

| Role | Can do |
| --- | --- |
| **Administrator** | Everything, including managing users and nodes, and reading the audit log |
| **Observer** | Sees status, nodes, users and, later, copies, activity and alerts. Cannot change anything or start operations. Never sees stack definitions (in progress) and has no access to the audit log |

Use the observer role for people who only need to watch. Keep at least two administrators, so
that one can reset the other's two-factor sign-in.

### Managing users (administrators)

On **Users**, every change asks for a fresh code (see [Confirmation codes](#confirmation-codes-step-up)).

- **New user**: username, temporary password (at least 12 characters), role and language. Send
  the password through a private channel. The user sets up two-factor sign-in at first sign-in.
- **Change role**: administrator or observer.
- **Disable** / **Enable**: a disabled user cannot sign in and their sessions end at once.
- **Reset two-factor**: removes the user's authenticator and recovery codes and ends their
  sessions; they set up two-factor sign-in again at the next sign-in.
- At least one enabled administrator must remain: the last one cannot be demoted or disabled.
- Your own account cannot be changed on this page; use **Settings**.

The column **Two-factor** shows "Active" or "At first sign-in".

### Your settings

- **Language**: stored with your account, on every device.
- **Theme**: same as system, light or dark; stored in this browser only.
- **Password**: needs your current password and a fresh code. Changing it signs out your other
  sessions.

## Two-factor sign-in and recovery codes

Two-factor sign-in is mandatory for every account. Ferryway uses time-based 6-digit codes
(TOTP, 30 seconds); any authenticator app or password manager that supports them works. Scan the
QR code, or type the key shown if you cannot scan.

**Recovery codes.** When you set up two-factor sign-in you get 10 recovery codes, shown once.
Store them somewhere safe, away from the device with your authenticator.

- Each code lets you **sign in** once, instead of the app code.
- Recovery codes are **not accepted as confirmation codes** for sensitive actions: those always
  need the authenticator app.
- There is no way yet to generate new codes yourself. If you lost your authenticator or used up
  your codes, sign in with a remaining code (if any) and ask another administrator to **Reset
  two-factor** on your account; you then set it up again at the next sign-in.

## Confirmation codes (step-up)

Sensitive actions ask for a fresh code from your authenticator app, even though you are signed
in. This limits what a stolen session can do.

- A code is accepted once: if you have just used it, wait for the next one.
- Wrong codes count towards the 5-attempt lockout.
- If the action is refused for another reason (for example a name already taken), the same code
  can be used again for the retry.

Actions that ask for a code:

| Action | Status |
| --- | --- |
| Create a user, change a role, disable or enable a user, reset a user's two-factor sign-in | Built |
| Change your own password | Built |
| Create a command to add a node, revoke a node, delete a node | Built |
| Change node settings (agent image, certificate lifetime; API only) | Built |
| Show a stack definition in clear, download it | In progress |
| Add, change or delete a Portainer instance; add a node through Portainer | In progress |
| Restore in place, migrate, change or delete a destination, delete a copy by hand | Planned |

Actions that delete or revoke something also ask you to type the name of the node (and later of
the stack).

## Audit log

**Audit log** (administrators only) records every user action and every automatic action: when,
who (or "System"), what, on which target, from which address, with which result (success, failure
or denied), plus details that never contain secrets. Entries cannot be changed or deleted by
hand.

- **Filters**: user (name or id), action (for example `user.create`), result, and a date range
  (from inclusive, to exclusive).
- **Export**: CSV or JSON of the filtered entries. Exports are recorded in the log too.
- **Retention**: entries older than 365 days are removed automatically (a "System" entry
  `maintenance.purge` records each removal).

Main actions recorded today:

| Area | Actions |
| --- | --- |
| Sign-in | `auth.login`, `auth.mfa`, `auth.logout`, `auth.locked`, `auth.step_up` (refused confirmation codes), `auth.forbidden` (action refused by role) |
| Users | `user.create`, `user.update`, `user.update_self`, `user.password` |
| Setup | `setup.code`, `setup.admin`, `setup.admin_totp`, `setup.master_key`, `setup.master_key_confirm`, `setup.globals`, `setup.finish` |
| Nodes | `node.enrollment_create`, `node.enroll`, `node.certificate_issue`, `node.certificate_renew`, `node.revoke`, `node.delete`, `settings.nodes` |
| Other | `audit.export`, `maintenance.purge` |

Stage 4 adds, among others, `inventory.request`, `definition.read_request`, `definition.reveal`,
`definition.download`, `stack.update`, `stack.component.update`, `stack.delete` and
`portainer.create|update|delete|test` (in progress).

## Nodes

**Nodes** lists the Docker hosts that run a Ferryway agent. The list refreshes itself every 5
seconds while the page is open; if a refresh fails, a notice tells you the list may be out of
date and Ferryway keeps trying. Observers see the list; only administrators add or remove nodes.

Columns: name, status, agent (version and protocol), Docker (version and API), last contact,
actions.

**Status**

| Status | Meaning |
| --- | --- |
| **Connected** | The agent's channel is open and the agent was heard from in the last 90 seconds (it sends a heartbeat every 30 seconds) |
| **Unreachable** | No open channel, or nothing heard for 90 seconds. Check that the agent container runs on the host and can reach the central's agent port. An alert after 10 minutes is planned |
| **Revoked** | The node's certificate was revoked; it can no longer connect. It can now be deleted |

**Warnings next to a node**

| Badge | Meaning and what to do |
| --- | --- |
| **Agent to update** | The agent speaks an older protocol version. It still works, but the next version of Ferryway may refuse it: update the agent. A summary above the list counts these nodes |
| **Docker not answering** | The agent is connected but cannot talk to the Docker daemon: check that Docker runs and that the agent can reach its socket |
| **Docker too old** | Docker Engine older than 28: update Docker on the node |
| **Clock out of sync** | The node's clock differs from the central's by more than 60 seconds. Certificates depend on time: synchronise the clock (NTP) |

Adding and removing nodes is described in the installation guide:
[add a node](install.md#add-a-node-with-the-pasted-command),
[remove a node](install.md#remove-a-node).

In progress: an "inventory stale" warning (no inventory for 30 minutes), a warning when two
nodes or Portainer environments report the same Docker engine ID (cloned hosts), and
**Inventory details** under each node name: volumes and networks of Compose projects that have
no container (no backup includes them), how many Ferryway containers were left out, and the
warnings of the last inventory. When you delete a node whose host was enrolled again as another
node, Ferryway removes nothing and shows no removal command: the new agent uses the same
container and volume names.

## Stacks and standalone containers (in progress)

Ferryway protects two kinds of units, and treats them the same way:

- **Compose projects**: containers that share a Compose project label, whether started with
  `docker compose` on the node or as a Portainer stack.
- **Standalone containers**: containers started with `docker run` (or from Portainer's container
  pages) that belong to no Compose project. Each one is a unit of its own, labelled
  **Container**, with its own schedules, retention and backup history (planned features). Its
  volumes, bind folders and image get the same include or exclude choice as a stack's, and a
  restore recreates the container from its saved Docker description.

In this manual "stack" means either kind.

The agent sends the central an inventory of the node when it connects, every 10 minutes and when
an administrator asks. Ferryway's own containers (agent, service containers, central) are left
out. Stacks that disappear from a node are marked **missing**, never deleted automatically; an
administrator can delete a missing stack by typing its name.

**Stacks page** (grouped by node, with a node filter): name, kind (Compose, Portainer or
Container), running and total containers, health, definition state, a "database" badge, a
"missing" badge, last seen.

**Stack page**, three tabs:

- **Components**:
  - containers with state, health and restart policy (one-off containers greyed out);
  - volumes and bind folders, each with an include switch;
  - networks;
  - images, with a hint on where they come from (pulled or built locally) and an include
    switch.

  Everything is included by default. Containers and networks have no switch: they are part of
  the definition, which is always saved. Some components are locked out, with the reason shown:
  - system folders bound into a container (`/`, `/proc`, `/sys`, `/dev`, `/run` including the
    Docker socket, the time and network files in `/etc`, Docker's data directory);
  - network volumes (NFS, CIFS, volume plugins), which are recreated from the definition rather
    than copied.

  Excluding an image matters only once copies of locally built images exist (a later phase).
- **Definition** (administrators only), see below.
- **Settings**: the "contains a database" flag, with the value Ferryway detected and **Reset to
  automatic**. Ferryway sets the flag when an image looks like a known database (PostgreSQL,
  MySQL, MariaDB, MongoDB, Redis and others) and, when unsure, assumes yes. Your choice survives
  later inventories until you reset it.

### Stack definitions (in progress)

Ferryway saves how each stack is defined, so it can be recreated, from the best source available:

| Source | When | What is saved |
| --- | --- | --- |
| Portainer | The stack was created in a registered Portainer instance | Compose file, environment variables, stack type, Git origin (repository address without credentials, branch, path) |
| Compose files on the node | A Compose project started outside Portainer | The files named in the Compose labels, the `.env` of the working directory, env files inside it |
| Docker | Always, as a fallback; the only source for standalone containers | Full description of the containers, their networks and volumes |

**Definition state** on the Stacks page:

| State | Meaning |
| --- | --- |
| Up to date | The files match what the containers run |
| Files newer than containers | The Compose files or `.env` changed since the containers were created, or a service in the files has no container yet. Ferryway saves what it finds and falls back to the Docker description |
| Moved | A Compose file is no longer at the path the containers were started from |
| Not compared | The comparison was not possible (for example a very different Compose version on the node) |
| Read from Docker / Read from Portainer | No file comparison is made: a standalone container is defined by its Docker description, a Portainer stack by what Portainer keeps |
| Not read yet | The agent has not sent the definition yet (it is read after each inventory that finds a change, and every 24 hours) |

The **Definition** tab lists versions (a new version is kept only when the content changes),
shows a version and the differences between two versions with **secret values hidden**, and has
**Read now**. **Show in clear** and **Download** need a confirmation code and are recorded in the
audit log. Definitions are stored encrypted and never appear in logs or notifications. Hiding
values is best effort (a password under an innocent-looking name may stay visible), which is why
even the masked view is for administrators only.

### Portainer (in progress)

Portainer is optional. Ferryway uses it only to read (and later recreate) stack definitions and
to install agents; backup data never goes through Portainer.

**Settings → Portainer**: add an instance with its address and an administrator's API key (the
key is never shown again). Adding, changing or deleting an instance needs a confirmation code. To
change the address, plain HTTP or the trusted certificate, enter the API key again: the stored
key is sent only to the server it was confirmed for.

- HTTPS certificate: a certificate from a public authority works as is. Portainer's own generated
  certificate is valid only for `localhost`, so Ferryway shows its SHA-256 fingerprint and asks you
  to **trust this certificate**; if it ever changes, connections fail with "certificate changed"
  and you confirm again. You can also give your own CA certificate. Plain HTTP is possible only
  with an explicit opt-in and a warning.
- **Test** shows the Portainer version and the number of environments. Supported: 2.39.x and
  2.45.x; other versions get a warning.
- Environments are listed with their type and the node they are linked to. Ferryway links an
  environment to a node when both report the same Docker engine ID. Only Docker environments
  (local socket or Docker API, and Portainer Agent) are supported; Edge and Kubernetes
  environments are shown greyed out.

## Planned features

These pages are described in the specification and not built yet. All of them work the same for
Compose stacks and standalone containers.

### Destinations (planned)

Where copies are stored: NAS (NFS or local path), SMB, SFTP, FTP(S), S3-compatible storage. A
connection test, space used and the state of each repository. Only the central writes to
destinations; nodes never see their credentials.

### Backups (planned)

Each stack (or standalone container) gets its own encrypted restic repository. A backup stops the
stack in reverse dependency order, copies the included volumes and bind folders, and restarts the
containers that were running, in every case, then checks that they are healthy. The most severe
alert is raised if a stack does not come back. Retention, pruning, integrity checks and secondary
copies run on the central. Copies can also be started by hand.

### Schedules (planned)

Backup rounds: a name, a time, days, a time zone, the stacks and containers in order,
on or off, an optional heartbeat address for an external monitor, history of runs and **Run
now**.

### Restore (planned)

A guided procedure: choose a copy, the mode (into the same stack or into new volumes), the target
node, then confirm. Restoring in place asks for a confirmation code and the typed stack name. A
standalone container is recreated from its saved Docker description. Regular restore tests are
planned as well.

### Migration, activity and alerts (planned)

Moving a stack or container to another node with checks, pre-copy and a final confirmation; a
page of operations with steps and live logs; alerts in the interface and on external channels.
