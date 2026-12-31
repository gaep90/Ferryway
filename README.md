<div align="center">

<picture><source media="(prefers-color-scheme: dark)" srcset="branding/github/readme-dark.png"><img alt="Ferryway: backup, restore and migration of Docker stacks" src="branding/github/readme-light.png"></picture>

**Back up your Docker stacks across a few hosts, and bring them back where you need them.**<br>
Self-hosted, with one web interface. Compose projects, Portainer stacks and standalone containers.

[Quick start](#quick-start) · [Installation guide](docs/install.md) · [User manual](docs/manual/README.md) · [Security](SECURITY.md)

</div>

> [!WARNING]
> **Early version.** Ferryway is young. Keep another backup of data you cannot afford to lose.

<picture><source media="(prefers-color-scheme: dark)" srcset="docs/images/overview-dark.webp"><img alt="The Overview page: every stack with its health, last copy, last 14 days and next copy" src="docs/images/overview-light.webp"></picture>

<div align="center"><sub>The Overview, with sample data.</sub></div>

## What it does

<table>
<tr>
<td width="33%" valign="top" align="center">

<picture><source media="(prefers-color-scheme: dark)" srcset="branding/web/features/consistent-backup-dark.svg"><img alt="" src="branding/web/features/consistent-backup-light.svg" height="150"></picture>

**A short stop**

The first copy runs while the stack is on. The stack then stops only to copy what changed.

</td>
<td width="33%" valign="top" align="center">

<picture><source media="(prefers-color-scheme: dark)" srcset="branding/web/features/restore-anywhere-dark.svg"><img alt="" src="branding/web/features/restore-anywhere-light.svg" height="150"></picture>

**Restore where you need it**

In place, into new volumes, or the whole stack on another node.

</td>
<td width="33%" valign="top" align="center">

<picture><source media="(prefers-color-scheme: dark)" srcset="branding/web/features/encrypted-append-only-dark.svg"><img alt="" src="branding/web/features/encrypted-append-only-light.svg" height="150"></picture>

**Encrypted on the node**

restic encrypts before the data leaves. A node can add copies, never delete them.

</td>
</tr>
<tr>
<td width="33%" valign="top" align="center">

<picture><source media="(prefers-color-scheme: dark)" srcset="branding/web/features/integrity-checks-dark.svg"><img alt="" src="branding/web/features/integrity-checks-light.svg" height="150"></picture>

**Checked every week**

Old copies go by your rules, and the repositories are verified in a maintenance window.

</td>
<td width="33%" valign="top" align="center">

<picture><source media="(prefers-color-scheme: dark)" srcset="branding/web/features/alerts-monitoring-dark.svg"><img alt="" src="branding/web/features/alerts-monitoring-light.svg" height="150"></picture>

**It tells you**

Alerts in the interface, by email, on Telegram or to a webhook. Heartbeat for an external monitor.

</td>
<td width="33%" valign="top" align="center">

<picture><source media="(prefers-color-scheme: dark)" srcset="branding/app/setup-master-key-dark.svg"><img alt="" src="branding/app/setup-master-key-light.svg" height="150"></picture>

**Survives its own loss**

With the master key and one destination you rebuild a lost central, or open the backups with plain restic.

</td>
</tr>
</table>

Ferryway also saves what is needed to recreate each stack: the Compose files and `.env`, the
Portainer stack, or the container description. Accounts have two roles and mandatory two-factor
sign-in, with an audit log. The interface is in English and Italian.

**Migration.** A guided procedure moves a whole stack to another node: checks first, a first copy
while it runs, a short switch, and a way back until you confirm. The stack never runs on two nodes
at once. Nodes can be in Portainer or not. [How it works](docs/manual/migration.md).

## How a backup runs

<picture>
  <source media="(max-width: 600px) and (prefers-color-scheme: dark)" srcset="docs/images/backup-dark-phone.webp">
  <source media="(max-width: 600px)" srcset="docs/images/backup-light-phone.webp">
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/backup-dark.webp">
  <img alt="The common way keeps the stack stopped for the whole copy. Ferryway copies everything new while the stack is on, then stops it only to send the files that changed meanwhile." src="docs/images/backup-light.webp">
</picture>

The copy you restore is always taken with the stack stopped, databases included. How long the stop
lasts depends on how much changed. Some cases, such as the first copy on a destination, read
everything again while stopped: [when and why](docs/manual/backups-and-schedules.md#what-is-read-again-while-the-stack-is-stopped).

## How it fits together

<picture>
  <source media="(max-width: 600px) and (prefers-color-scheme: dark)" srcset="docs/images/architecture-dark-phone.webp">
  <source media="(max-width: 600px)" srcset="docs/images/architecture-light-phone.webp">
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/architecture-dark.webp">
  <img alt="Agents on the Docker nodes encrypt the data and send it to the central over mutual TLS. The central writes it to your destinations; a node can add copies, never delete them." src="docs/images/architecture-light.webp">
</picture>

- **Nodes open the connection, never the central.** No inbound port on the nodes.
- **An agent runs a closed list of operations:** no shell and no free Docker command.
- **A master key, shown once at installation, protects every secret and repository.** Without it
  nobody can read the backups: keep it outside Ferryway.

More in [architecture](docs/architecture.md) and [security](docs/security.md).

## Restore

<picture><source media="(prefers-color-scheme: dark)" srcset="docs/images/restore-dark.webp"><img alt="The guided restore: in place, into new volumes, or the full stack on another node" src="docs/images/restore-light.webp"></picture>

| Mode | What happens to the stack |
| --- | --- |
| **In place** | It stops, the copy takes the place of its data, it starts again. A safety copy of the current data is made first. |
| **Into new volumes** | It is not touched. You mount the new volumes where you need them. |
| **Full stack on another node** | It is recreated there with its data, and keeps its copies and history. |

## Quick start

You need a Linux machine of its own for the central, with Docker Engine 28 or later and the
Compose plugin. Images are published for amd64 and arm64:

```sh
curl -fLO https://raw.githubusercontent.com/gaep90/Ferryway/main/compose.yaml
docker compose up -d
docker compose logs app | grep 'Setup code'
```

[`compose.yaml`](compose.yaml) is all it needs, also as a Portainer stack: from this repository, or
pasted in the editor. Its variables are optional and listed at the top.

1. Put your HTTPS reverse proxy in front of port 8080 and set `FERRYWAY_TRUSTED_PROXIES`.
2. Open the web interface and follow the wizard with the setup code. **Save the master key.**
3. Add a destination, then your nodes: one command to paste, or through Portainer.
4. Choose a destination for each stack and create a backup schedule.

The [installation guide](docs/install.md) explains every step, and how to build the images
yourself.

## Documentation

- **[Installation guide](docs/install.md):** requirements, ports, first sign-in, nodes, upgrades.
- **[User manual](docs/manual/README.md):** destinations, stacks, schedules, retention, restore,
  alerts, users.
- **[Offline recovery tool](tools/recover/README.md):** open the backups without a central.
- **[Changelog](CHANGELOG.md)** and **[security policy](SECURITY.md)**.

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

Repository layout, test options and rules for contributions: [CONTRIBUTING.md](CONTRIBUTING.md).

## License

Ferryway is free software under the GNU Affero General Public License, version 3.
See [LICENSE](LICENSE). The third-party programs and libraries shipped in the images
(restic, rclone, Compose, the Python, Go and npm dependencies, the Inter and Space Grotesk
fonts) keep their own licences: [THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md) lists them,
and the images carry their licence texts in `/usr/share/doc/ferryway/`.
