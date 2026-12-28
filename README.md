<picture>
  <source media="(prefers-color-scheme: dark)" srcset="branding/github/readme-dark.png">
  <img alt="Ferryway" src="branding/github/readme-light.png">
</picture>

Self-hosted backup and restore of Docker stacks and standalone containers across a few Docker
hosts, from one web interface.

> **Status: pre-release.** Ferryway is under active development and has no published release
> yet. Do not trust it with data you cannot afford to lose, and keep another backup until a
> release says otherwise.

## What it does

The first version covers four things: **nodes, agents, backup and restore**. Moving a stack
from one node to another while it keeps running (migration) comes in a later version.

- **Nodes and agents.** Each Docker host runs a small agent container. You add a host by
  pasting one `docker run` command, or through Portainer if the host is managed there.
- **Inventory.** The agent finds every Compose project, Portainer stack and standalone
  container on its host, with their volumes, bind folders, networks and images. You choose
  which volumes and folders go into the backup; system folders are always left out.
- **Definitions.** Ferryway saves what is needed to recreate each stack: the Compose files and
  `.env`, the Portainer stack, or the container description read from Docker. Definitions are
  stored encrypted and never appear in logs or notifications.
- **Backups in two passes.** The first copy runs while the stack is on. Then the stack stops,
  restic copies only what changed, and the stack starts again in every case and is checked for
  health. A per-stack option reads everything again while the stack is stopped. Backup rounds run a list of stacks at a set time, one stack
  at a time per node, and can call a heartbeat address for an external monitor.
- **Retention and integrity.** Old copies are removed by rules you set per stack (by default 7
  daily, 4 weekly and 6 monthly), and a weekly maintenance window frees space and checks the
  repositories.
- **Restore.** A guided restore puts a copy back in place (after a safety copy of the current
  data), into new volumes, or recreates the whole stack on another node.
- **Alerts.** Problems show in the web interface and can be sent to Telegram or to any webhook.
- **Recovery.** An encrypted copy of Ferryway's own catalog is kept next to the backups. With
  the master key and one destination you can rebuild a lost central, or open any backup with
  plain restic and a small offline tool.
- **Users.** Local accounts with mandatory two-factor sign-in, two roles (administrator and
  observer) and an audit log. The interface is in English and Italian.

## How it fits together

```text
 Docker node                         Central (dedicated VM or LXC)              Destinations
 +--------------------------+        +------------------------------------+    +----------------+
 | agent container          | --->   | Caddy, port 8443 (mutual TLS)      |    | local / NFS    |
 |  - opens the channel     |        |   commands  -> application         |    | SMB            |
 |  - fixed operations only |        |   data      -> rclone serve restic | -> | SFTP           |
 | restic (short-lived      | --->   |               (append-only for     |    | FTP / FTPS     |
 |  service container)      |        |                the nodes)          |    | S3             |
 +--------------------------+        | application, port 8080             |    +----------------+
                                     |   web interface, API, scheduler,   |
                                     |   catalog, certificate authority   |
                                     +------------------------------------+
```

- **The central** is one Docker Compose project on a machine of its own. It serves the web
  interface and the API on port 8080 (behind your HTTPS reverse proxy), plans the work, keeps the
  catalog and is the only part that knows the destination credentials.
- **The agent** on each node opens a connection to the central's agent port, 8443, and keeps it
  open; the central never connects to a node. Caddy on the central checks each node's client
  certificate (mutual TLS). The agent runs only a closed list of fixed operations: no shell and
  no free Docker command.
- **The data path.** restic runs on the node, encrypts the data there and sends it through the
  agent port to `rclone serve restic` on the central, which writes it to the destination.
  rclone runs in append-only mode for the nodes: a node can add data but cannot delete or
  overwrite a copy. Each stack has its own restic repository on its destination (one per
  destination it has used, when its copies were kept on an older one after a change).
- **Keys.** A master key, created at the first installation and shown once, protects every
  stored secret and every repository. Without it nobody can read the backups.

## Quick start

There are no published images yet: you build them from this repository. You need a Linux
machine with Docker Engine 28 or later, the Compose plugin and bash.

```sh
git clone https://github.com/gaep90/Ferryway.git ferryway && cd ferryway
./dev images                                     # builds ferryway-central:dev and ferryway-agent:dev
docker compose -f deploy/central/compose.yaml up -d
docker compose -f deploy/central/compose.yaml logs app | grep 'Setup code'
```

Then put an HTTPS reverse proxy in front of port 8080, open the web interface and follow the
setup wizard: setup code, administrator, two-factor sign-in, master key, agent address. Save the
master key outside Ferryway. Add a destination, add your nodes, choose a destination for each
stack and create a backup round.

The [installation guide](docs/install.md) explains every step, including the settings you must
change (`FERRYWAY_TRUSTED_PROXIES`) and how to get the agent image onto the nodes.

## Documentation

- [Installation guide](docs/install.md): requirements, the central, first sign-in, nodes,
  upgrades, uninstall.
- [User manual](docs/manual/README.md): concepts, destinations, stacks, backups and rounds,
  retention, restore, alerts, users, recovery, troubleshooting, security.
- [Offline recovery tool](tools/recover/README.md).
- [Reporting a vulnerability](SECURITY.md).

## Repository layout

| Path | Content |
| --- | --- |
| `central/` | Python application (FastAPI): API, scheduler, catalog, migrations, tests |
| `agent/` | Go agent |
| `web/` | Vue 3 web interface and its message catalogs |
| `proto/` | Agent channel schema, shared by the Go and Python code |
| `deploy/` | Dockerfiles and the Compose file of the central |
| `tools/recover/` | Offline recovery tool |
| `docs/` | Installation guide, user manual, architecture |
| `spikes/` | Checks of the external tools Ferryway relies on |

## Development

Only Docker and bash are needed on the host; the toolchains run in pinned containers.

```sh
./dev help        # list the commands
./dev test        # Python, Go and web tests
./dev lint        # linters and type checks
./dev images      # build the central and agent images
./dev e2e         # end-to-end test with real containers (tests/e2e/README.md)
./dev e2e-ui      # the same stack driven by a browser
```

The Python suites (`./dev py-test`, on PostgreSQL `./dev py-test-pg`, with real restic
`./dev py-test-restic`, and their variants) run in parallel worker processes (pytest-xdist).
Each worker has its own temporary directories, SQLite files, PostgreSQL databases (one
throwaway server, a database per test) and local ports.

| Variable | Effect |
| --- | --- |
| `FW_TEST_WORKERS` | Number of worker processes; default two thirds of the CPUs, at least 1 and at most 4. `FW_TEST_WORKERS=1` runs the tests in one process, as needed for `-s` or `--pdb`. |
| `FW_TEST_GC_PROBE` | A file path under the repository (for example `.cache/gc.log`): every full garbage collection longer than 1 s is logged there with its test, the heap size and the worker; every 100 tests of a worker a heap line is added. Off by default. |
| `FW_TEST_PREFIX`, `FW_TEST_NAME_PREFIX` | Prefix of the throwaway containers and networks of `py-test-pg-prefixed` and the restic commands, for jobs sharing one Docker Engine. |

See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

Ferryway is free software under the GNU Affero General Public License, version 3.
See [LICENSE](LICENSE). The third-party programs and libraries shipped in the images
(restic, rclone, Compose, the Python, Go and npm dependencies, the Inter and Space Grotesk
fonts) keep their own licences: [THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md) lists them,
and the images carry their licence texts in `/usr/share/doc/ferryway/`.
