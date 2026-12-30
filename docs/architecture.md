# Architecture

How Ferryway is put together: the parts, what runs where, how they talk to each other and how
backup data travels from a Docker node to a destination. Written for operators deciding whether
to run Ferryway and for contributors who want to find their way around.

For the threat model and the security boundaries, see [security.md](security.md).

> **Status legend.** This page describes the first release. Each feature carries one of these
> marks:
>
> - **Built**: implemented and tested in the first release.
> - **Planned**: described in the specification for a later version, not implemented yet.
>
> Anything not marked otherwise is built.

## Overview

Ferryway has three parts:

- **The central**: one installation per site, on a dedicated machine (VM or LXC container),
  separate from the Docker nodes it protects. It runs the web interface and the API, holds the
  catalog, schedules work, issues certificates and is the only part that writes to destinations.
- **The agent**: a small Go program in a container on each Docker node. It runs a closed list of
  fixed operations asked for by the central and nothing else.
- **Destinations**: where backups are stored: a NAS (NFS or local path), SMB, SFTP, FTP(S) or
  S3-compatible storage. They only ever see encrypted data.

Portainer is optional. When present, the central uses it only to read and recreate stack
definitions; volume data never goes through Portainer.

```mermaid
flowchart LR
  subgraph NODE["Docker node"]
    AG["Agent<br/>fixed operations only<br/>local journal on disk"]
    SC["Service container<br/>restic reads and encrypts<br/>volumes mounted read-only"]
    ST["Stack<br/>containers, volumes, bind folders"]
    AG --> SC --> ST
  end
  subgraph CENTRAL["Central (dedicated machine)"]
    PX["Agent-port proxy<br/>checks node certificates<br/>asks the app for permission"]
    APP["Application<br/>API, web UI, catalog,<br/>scheduler, CA"]
    RC["rclone serve restic<br/>append-only for nodes"]
    DB["Database and key file<br/>secrets encrypted"]
    PX --> APP
    APP --- DB
  end
  PT["Portainer (optional)<br/>stack definitions"]
  AL["Alerts and external monitor"]
  DS["Destinations<br/>NAS, SMB, SFTP, FTP, S3"]
  AG <-- "commands: channel opened by the agent" --> PX
  SC -- "encrypted data" --> PX
  PX -- "encrypted data" --> RC
  RC -- "encrypted data" --> DS
  APP <-- "definitions" --> PT
  APP --> AL
```

A node never talks to a destination. Encrypted data enters the central and only the central
writes it out.

## Components

### Central

| Piece | Role | Status |
| --- | --- | --- |
| Application (Python, FastAPI) | REST API under `/api/v1`, serves the Vue web UI, users, sessions, 2FA, roles, audit log, settings, master key and derived keys, private certificate authority | Built |
| Agent endpoints of the application | Enrolment and the WebSocket command channel, on an internal port only | Built |
| Agent-port proxy (Caddy) | Terminates mutual TLS on the agent port, forwards the verified node identity to the application | Built |
| Data permission check | Answers the proxy, request by request: may this node read or write this repository path now? | Built |
| `rclone serve restic` | One process per destination on a unix socket shared only with the proxy, append-only towards nodes, supervised and restarted by the application | Built |
| Catalog of stacks, definitions, Portainer client | Inventory of every node, stacks and standalone containers, versioned encrypted definitions, Portainer instances and agent installation through Portainer | Built |
| Alerts and notifications | Alerts in the web app, Telegram and generic webhook channels (optional HMAC signature), retries, a health endpoint for external monitors (`/api/v1/health`), a heartbeat ping sender for the rounds | Built |
| Restore | Restore plans checked before anything changes, three modes (in place with a safety copy, into new volumes, the whole stack on another node with rollback and a single node running it), stop and start of a stack as agent operations, wizard, progress page and a Restores section on the stack page | Built |
| Scheduler | Backup rounds: ordered stacks per round, one stack at a time per node, a cap on nodes working at once, missed runs recorded and alerted, heartbeat ping; retention by snapshot id after each round, weekly maintenance window with prune and a rotating integrity check, unknown copies; a copy of the catalog after each round (built). Secondary copies (planned) | Built |
| Overview | One page with the last round, stacks without a recent copy, unreachable nodes, space per destination, open alerts and repository maintenance (`GET /api/v1/overview`) | Built |
| Database | SQLite by default, PostgreSQL optional; same schema and migrations for both | Built |

Startup order of the application (built): migrate the schema (a copy of the SQLite database is
taken first), load the master key or enter setup mode, take the single-instance lease, purge
expired rows, serve. A second central pointed at the same database refuses to start.

### Agent

The agent is one static Go binary in a minimal image (amd64 and arm64). Status: **built** for
enrolment, channel, certificate renewal, Docker health, the two read operations (inventory, read a
definition), the backup, the restore operations, stop and start of a stack as operations of
their own, image export and import and the pre-migration checks.

- It mounts the Docker socket and a small state volume (private key, certificate, CA
  certificate, operation journal).
- It opens no listening port, does not use the host network and runs with a read-only root
  filesystem.
- It executes only fixed, typed operations: inventory, read a definition, back up, restore,
  create a volume or network, check images, recreate a stack, change restart policy, stop and
  start a stack, cancel, export and import an image, pre-migration checks (built).
  There is no free-form Docker command, no shell, no free path and no image chosen by the
  central. Names in parameters must belong to the node's inventory.
- One long operation at a time (a backup or a restore); the queue lives on the central
  (built).
- A local journal written before a container is stopped and updated at each step, read back at
  startup, guarantees that stopped containers are restarted even after a crash or a reboot
  (built for backups; restore ids are recorded on disk so a resent one never runs twice).

Access to the Docker socket is equivalent to root on the node (Docker's own guidance: "only
trusted users should be allowed to control your Docker daemon", see
<https://docs.docker.com/engine/security/>). This is why the agent container cannot run as a
non-root user and why the closed list of operations is the security boundary on the node.

### Service container (built)

To read a Compose project's files, the agent starts a short-lived helper container
from its own image with only the project's directories mounted read-only at their own paths, no
network, no Docker socket, a read-only root filesystem, every capability dropped except the one
that reads files of any owner, Docker's default seccomp profile without the file-handle system
calls, and memory and process limits (see the [stage 4 design](dev/stage4-design.md)).

To read or write stack data (built: backup and restore), the agent does not mount Docker's internal directories. It starts a
short-lived container from its own image with only that stack's volumes and bind folders
mounted: read-only for a backup, writable for a restore. The container runs restic and is
removed at the end. The repository password and the node's client certificate reach it on its
standard input and live on a `tmpfs`; stage 0 check E1 found them neither in `docker inspect`,
nor in `docker logs`, nor in `docker diff` (see
[the stage 0 report](../spikes/stage0/REPORT.md)).

### Web UI

Vue 3, served by the central, using the same public API as scripts, in English and Italian.
Built: setup wizard (new installation or restore of an existing one), sign-in with TOTP,
Overview, Nodes, Stacks and stack pages (components, include/exclude choices, definitions,
copies, schedules, retention, restores), Schedules, Activity, Restore wizard and progress,
Migration wizard and progress, Portainer, Destinations, Alerts and channels, Users and access
(single sign-on and API tokens included), Data protection (catalog copy, maintenance, restore
tests), Audit log, Telemetry. Preferences and Security of the signed-in user are in the menu of
their name.

## The three flows

Commands, data and definitions travel separately, each with its own protection.

| Flow | Between | Carries | Protection | Status |
| --- | --- | --- | --- | --- |
| Commands | Agent opens the channel, central sends operations | Fixed operations, results, progress, numbered log lines, heartbeats | TLS with certificates on both sides (mutual TLS); CA fingerprint pinned at enrolment | Built (channel, reads, backup, restore) |
| Data | Node to central, central to destination | Encrypted restic blobs | Node certificate, permission for every request, append-only towards nodes | Built |
| Definitions | Central and Portainer; from the node for stacks created outside Portainer | Compose file, `.env`, container description | Portainer API key; encrypted in the database; never in logs or notifications | Built |

### Command channel

The agent opens one WebSocket over mutual TLS to the agent port and keeps it open. The central
never connects to a node, so nodes need no inbound port. The message schema is a single
Protocol Buffers file ([`proto/ferryway/agent/v1/channel.proto`](../proto/ferryway/agent/v1/channel.proto))
from which Go and Python types are generated; one message per binary frame.

- On connect the agent sends `Hello` (versions, node details); the central picks the highest
  protocol version both sides know, or refuses with a message that says to update the agent.
  Today there is one protocol version (1). Once there is a second one, the central will accept
  the current and the previous version, so it can be upgraded before the agents. An agent build
  older than the central, on the same protocol version, refuses operation types it does not
  know: those operations fail (a restore says `agent_outdated`) until the agent is updated.
- The agent sends a heartbeat every 30 seconds with Docker health. A node is unreachable after
  90 seconds without a frame; an alert follows after 10 minutes.
- A new connection from the same node replaces the old one.
- Reconnection uses exponential backoff from 1 to 60 seconds with jitter.

Delivery rules for operations, meant to never stop a stack twice:

- Every operation has a unique id created by the central; the agent runs each id at most once.
- Every operation has a deadline; a late operation is refused.
- Before sending, the central re-checks that the schedule is enabled, the stack exists and the
  node is not revoked.
- If the connection drops mid-operation, the agent finishes the work. The central marks the
  operation "outcome unknown", keeps node and repository locked and does not create a
  replacement. On reconnect the agent reports its journal and the central records the real
  outcome.
- Log lines carry the operation id and a sequence number and are resent after a reconnect until
  acknowledged.

## Ports

| Port | Used by | How to publish | Status |
| --- | --- | --- | --- |
| 8080 | Browsers and scripts: web UI and API | Behind your own HTTPS reverse proxy; list its address in `FERRYWAY_TRUSTED_PROXIES` | Built |
| 8443 | Agents: command channel and backup and restore data | Directly, with no proxy that terminates TLS in front: node certificates must reach the central | Built |
| 8081 | Agent endpoints of the application, behind the agent-port proxy | Never published; internal network of the central only | Built |

The application accepts the node identity forwarded by the proxy only on the internal port,
never on 8080. Agent endpoints are not served on 8080 and the web API is not served on 8081.

## Node enrolment

```mermaid
sequenceDiagram
  autonumber
  actor Admin
  participant UI as Web UI / API
  participant C as Central
  participant A as Agent on node-example
  Admin->>UI: Add node (with 2FA code)
  UI->>C: create enrolment token
  C-->>UI: one-time token (valid 15 min, only its hash stored),<br/>CA fingerprint, docker run command
  Admin->>A: run the command on the node
  A->>C: TLS to the agent port
  Note over A: checks the presented CA against the pinned fingerprint<br/>sends nothing before the check passes
  A->>A: generates its private key (never leaves the node)
  A->>C: enrol: token + certificate signing request
  C->>C: token valid, unused, not expired: burn it,<br/>create the node, issue a 90-day certificate
  C-->>A: node certificate + CA certificate
  A->>C: open the command channel with the certificate (mutual TLS)
  C-->>A: Welcome (chosen protocol version, central time)
```

From then on the agent presents only its certificate; the token is ignored once a certificate
exists. Certificates last 90 days and are renewed automatically over the channel after two
thirds of their lifetime, with a new key each time. Revoking a node closes its open channel at
once and refuses its reconnections. On nodes managed by Portainer, the central can create the
agent container through the Portainer API instead of showing a command (checked against
Portainer 2.45.5 and 2.39.9).

## Data path and encryption

restic encrypts on the node and sends data through the central, which alone knows the
destination credentials.

```mermaid
flowchart LR
  subgraph NODE["Docker node"]
    V["Volumes and bind folders<br/>mounted read-only"]
    R["restic in the service container<br/>chunks, deduplicates, encrypts"]
    V --> R
  end
  subgraph CENTRAL["Central"]
    P["Agent-port proxy<br/>mutual TLS"]
    PERM["Permission check<br/>for every request"]
    RC["rclone serve restic<br/>--append-only"]
    P -. "may this pass?" .-> PERM
    P --> RC
  end
  D["Destination<br/>only encrypted files"]
  R -- "restic REST protocol,<br/>node certificate" --> P
  RC -- "destination credentials<br/>(known only to the central)" --> D
```

1. On the node, restic reads volumes and folders, splits them into chunks, removes duplicates
   and encrypts them.
2. restic speaks its REST protocol to the agent port with the node's certificate.
3. The proxy verifies the certificate and asks the application whether to let the request
   through. The data stream goes from the proxy to rclone without passing through the Python
   process.
4. `rclone serve restic --append-only`, one process per destination listening only inside the
   central, writes to the destination. Its configuration comes from the database; credentials
   stay in memory.

The permission check makes five tests on every request: valid certificate, node not revoked,
stack belongs to that node, an operation is running on that stack, path inside that stack's
repository. Outside an operation a node can neither read nor write anything.

There is one restic repository per stack. Repositories stay standard restic repositories.

How it is built:

- **Destinations.** Several can be registered (folder or NFS mount, SMB, SFTP, FTP/FTPS, S3);
  each stack uses exactly one, and its repository lives at `<root>/repos/<repository-id>` there
  (the id, not the stack name, so the destination learns nothing about stacks). Adding one runs
  a test that writes, reads and deletes a file first; adding, changing and removing ask for a
  fresh 2FA code. Credentials are stored encrypted and passed to rclone only as environment
  variables of its process, never on a command line or in a file.
- **The route.** The proxy matches `/repo/<destination>/<repository>/…`, asks the application
  (`forward_auth`) on every request, then passes the request to that destination's rclone on
  its unix socket. A new destination needs no proxy reload.
- **The permission.** A request passes only with a valid certificate of an active node, a raw
  path of the restic REST shape (no query, no `..`, no encoding tricks), and a *data grant*: a
  row tied to an operation in progress, assigned to that node, on that repository. A backup
  grant allows reading and adding files and deleting lock files; a restore grant allows reading
  only. A grant ends with its operation, at once when the node is revoked, and at its expiry.
- **The central's own access.** Repository creation and maintenance (forget by snapshot id,
  prune, check, unlock) run on the central with restic's `rclone:` backend, never while a grant
  is in force on that repository.

### Append-only

In append-only mode rclone refuses every delete except for lock files and refuses to overwrite a
file that already exists. Source: <https://rclone.org/commands/rclone_serve_restic/>. Stage 0
check C1 confirmed it on rclone 1.76.1: raw `DELETE` of a snapshot answered 403, overwriting an
existing key file answered 403, `restic forget` was refused, lock files could be created and
removed (see [the stage 0 report](../spikes/stage0/REPORT.md)).

| Who | Read | Add | Delete |
| --- | --- | --- | --- |
| Agent, on its own stacks' repositories, only during an operation | Yes | Yes | No |
| Agent, on other nodes' repositories | No | No | No |
| Central | Yes | Yes | Yes, for pruning |
| Whoever runs the destination | Encrypted data only | | |

Pruning and retention run only on the central.

### Secondary destination (planned)

A node writes only to the primary destination. The central fills secondary destinations with
`restic copy` after the stack has restarted, so downtime does not grow. The target repository
must be created with the same chunker parameters, or deduplication is lost (source:
<https://restic.readthedocs.io/en/stable/045_working_with_repos.html>).

## Key hierarchy

```mermaid
flowchart TD
  MK["Master key<br/>256 random bits<br/>shown once at setup"]
  DBK["Database secrets key<br/>AES-256-GCM"]
  RP["Repository password<br/>one per repository"]
  CK["Catalog key"]
  MK -- "HKDF-SHA256" --> DBK
  MK -- "HKDF-SHA256" --> RP
  MK -- "HKDF-SHA256" --> CK
  DBK --> ENC["Encrypted columns:<br/>TOTP secrets, CA private key,<br/>destination and Portainer credentials,<br/>channel secrets, stack definitions"]
  RP --> REPO["restic repository of one stack"]
  CK --> CAT["Catalog backup repository"]
```

- **Master key** (built): 32 random bytes, shown once during setup as 13 groups of base32
  characters; the operator retypes two groups to confirm it was saved. On the central it lives in
  its own file, separate from the database, readable only by the application (mode 0600; the
  central refuses to start if the file is readable by group or others). It is needed for
  unattended work at night.
- **Derived keys** (built): HKDF-SHA256 with distinct labels gives the database secrets key, one
  password per repository and the catalog key. Test vectors shared by the Python and Go code are
  in [`testdata/key-derivation-vectors.json`](../testdata/key-derivation-vectors.json).
- **Encrypted columns** (built): AES-256-GCM, with the table, column and row id as associated
  data so a value cannot be moved to another row or column.
- **What the agent gets** (built): only the password of the repository it is working on, for
  the duration of the operation, plus a time-limited data permission. Destination credentials
  never reach an agent.
- **Offline recovery**: with the master key, a small offline tool
  ([`tools/recover`](../tools/recover/README.md)) gives the password of any repository, which can
  then be opened with plain restic, without Ferryway; it also gives the catalog password
  ([recovery guide](manual/recovery.md)).

## Backup flow

```mermaid
sequenceDiagram
  autonumber
  participant C as Central
  participant A as Agent
  participant S as Service container
  participant P as Proxy + rclone
  participant D as Destination
  C->>C: round due: re-check schedule, stack, node; lock node and repository
  C->>A: Operation(id, backup, deadline, repository password, data permission)
  A-->>C: Accepted
  A->>A: write journal: containers to stop and their state
  A->>A: stop the stack (reverse dependency order)
  A->>S: start with stack volumes read-only, secrets on stdin
  S->>P: restic backup over mutual TLS (each request checked)
  P->>D: append encrypted files
  S-->>A: snapshot id, sizes
  A->>A: restart the containers that were running, wait until healthy
  A-->>C: Result(snapshot id, sizes) + numbered log lines
  C->>C: record the copy, release locks
  C->>D: later: retention, pruning, secondary copy, catalog copy
```

The agent restarts the stack in every case: success, error, timeout, cancellation, lost
connection, agent or node restart. Only containers that were running are restarted. If the stack
does not become healthy within the time limit, the most severe alert is raised.

## Losing the central

The central is protected by a copy of its own catalog (nodes, stacks, schedules, destinations,
copies, definitions, users, settings and the certificate authority), stored in a dedicated
repository on every destination and encrypted with a key derived from the master key. With the
master key and access to one destination, a new central can be rebuilt with "restore an existing
installation"; agents reconnect on their own if the central keeps the same address. Without the
central and without the catalog, the offline tool and restic still open every copy. Without the
master key, copies cannot be read by anyone. Procedure: [recovery guide](manual/recovery.md).

## What runs where

| Where | What | Holds |
| --- | --- | --- |
| Docker node | Agent container (no ports, read-only root, Docker socket, state volume); short-lived service containers during data operations | Its private key and certificate, the CA certificate, the operation journal. No destination credentials, no other node's repositories |
| Central machine | Application, agent-port proxy, rclone processes, database (SQLite file or PostgreSQL) | Master key file, database with encrypted secrets, CA, destination credentials in memory for rclone |
| Destination | Storage only | Encrypted restic repositories, catalog backup |
| Operator | Password manager or printed copy | The master key, kept outside Ferryway |
| Portainer (optional) | Unchanged | Stack definitions read and written by the central through its API |
