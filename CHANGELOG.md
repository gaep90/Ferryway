# Changelog

All notable changes are listed here. Versions follow major.minor.patch.

## Unreleased

- **Fixed:** the icon of "Running" did not turn.
- Migration: clearer notices about networks that get other internal addresses.
- **Fixed:** a migration downloaded images again on the new node, and failed when the registry denied
  access. It is a move: all the images are copied from the old node, also with `pull_policy: always`.
  Downloading them from the registry is now a choice made with the arrival node.
- When Portainer cannot download an image, the migration page says so.

## 0.4.0

Mostly corrections and simplifications from the first real installation.

- **Schedules** (they were called "rounds"): a schedule covers a whole node, and then new stacks join
  it by themselves, or only some stacks. It can set the destination of all its stacks.
- **NFS destinations**: enter the server and the shared folder. Nothing to mount on the host. Local
  folders are a type of their own, with `/srv/ferryway-backup` proposed.
- **Nodes outside the network**: a second, public address for the agents, chosen per node and checked
  before the installation, with an nginx example for port 443 (`deploy/nginx/agents-443.conf`). An
  upload limit per node.
- **Portainer Edge Agent** environments work like the others, and the definitions of Edge Stacks are
  read from Portainer. Not in asynchronous mode.
- **Backup now** asks for a destination when the stack has none, and is followed on the page of the
  stack. **Activity** lists the scheduled backups; the manual ones with a filter.
- **Time stopped**: calculated from a measure of the node and of the data that changed. Above 30
  minutes the stack is not stopped until an administrator confirms.
- **Two-factor code** no longer asked to add or change nodes, destinations, schedules and settings. It
  still protects deletions, restores, secrets, access and the decisive steps of a migration.
- **Menu**: preferences and security under your name, Portainer under Infrastructure, users, data
  protection and telemetry under System.
- **Portainer**: the address needs no `https://` (HTTPS is tried first, the API key is not sent in the
  attempt); it is the first choice when adding a node; before installing, Ferryway says what it
  creates, and at the end how to remove it. Stacks are matched before their definitions are read.
- **Master key**: download it as a text file, or generate another one before confirming it.
- The address and port for agents are filled in by the setup wizard.
- A new repository gets its first full check 14 days after its creation, not at once.
- **Fixed:** with an IP address as the "address for agents" no agent could enrol; it worked only with a
  host name. The correction is in `deploy/central/Caddyfile`: update that file too, then recreate the
  `caddy` container.
- **Fixed:** the copy buttons did not work over plain HTTP; form errors stayed after the correction;
  the day mark of the Overview did not follow the last result.
- A named volume mounted at `/srv/ferryway-backup` works as a local destination without a `chown`.

## 0.3.0

- **Automatic restore test:** once a month Ferryway restores the latest copy of the stack tested
  longest ago into temporary volumes, checks it against the list saved with the copy and removes
  it. The stack is not stopped. Runs on the stack's node or on a test node; "Test now" on every
  stack; a critical alert when a copy does not come back.
- **Second destination:** chosen stack by stack. Ferryway copies every backup there once the stack is
  running again, with the same retention rules. If the main destination is lost, the second one
  becomes the main one, for one stack or for all of them.
- **Open a copy:** walk through its folders and download a file, or a folder as a zip, without a
  restore. Administrators only, with a step-up code; works with the node off.
- **Agents update by themselves** after the central, one node at a time, with or without Portainer.
  If the new agent does not connect, the old one comes back. Agents up to 0.2.0 need one last update
  by hand.
- **API tokens:** read-only tokens for scripts and monitoring tools, with an expiry.
- **OIDC sign-in:** an account of a service such as Authentik or Keycloak instead of the password.
  New users get in as observers at their first sign-in (can be switched off); existing ones link their
  account. The two-factor code stays.
- **Optional telemetry,** off by default, with the exact message shown before you switch it on.
- **Alerts by email:** a new kind of channel, with STARTTLS or TLS and up to 20 recipients.
- **Fixed, on PostgreSQL:** a migration started at the moment its check expired could end up cancelled.
- **Fixed, on SQLite:** the database stayed locked while the central compared its catalog with the
  destinations, or asked Portainer before a full restore. If that took more than 5 seconds, node
  checks and alerts could fail in the meantime.

## 0.2.0

- **Migration:** move a whole stack, with its data, to another node. Checks on both nodes, a first
  copy while the stack runs, a short switch, then confirm or go back. The stack never runs on two
  nodes at once. Works between Docker and Portainer nodes in every combination; images built
  locally and external networks (macvlan included) go along.
- **Backup of Portainer's configuration** to every active destination, at the time you choose, with
  a guided restore. Every archive is opened and checked before it counts as a copy.
- **Restore on another node** pauses the Git updates of a Portainer stack and puts them back.
- Update the central first, then every agent: an older agent does not know the new operations.

## 0.1.0

First version, an early one: keep another backup of data you cannot afford to lose.

- **Nodes and agents:** one agent container per Docker host, enrolled with one command or through
  Portainer, connected to the central over mutual TLS. Agents run a closed list of operations.
- **Inventory and definitions:** Compose projects, Portainer stacks and standalone containers,
  with their volumes, bind folders, networks and images. Definitions are stored encrypted.
- **Destinations:** local or NFS folder, SMB, SFTP, FTP/FTPS and S3, append-only for the nodes.
- **Backups in two passes:** a first copy while the stack is on, then a short stop to copy only
  what changed. Scheduled rounds, heartbeat address, optional full read while stopped.
- **Retention and checks:** rules per stack, weekly clean-up and repository checks.
- **Restore:** in place after a safety copy, into new volumes, or the whole stack on another node.
- **Recovery:** encrypted copy of the catalog next to the backups, and an offline tool that needs
  only the master key.
- **Users and alerts:** two roles, mandatory two-factor sign-in, audit log, Telegram and webhook.
- **Web interface** in English and Italian, with three Overview layouts chosen by each user.
