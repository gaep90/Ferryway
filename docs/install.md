# Installation guide

How to install the Ferryway central with Docker Compose, complete the setup wizard, save the
master key and connect the first Docker nodes. For how the parts fit together, see
[architecture.md](architecture.md); for the security model, see [security.md](security.md); for
day-to-day use, see the [user manual](manual.md).

> **Status legend.** Ferryway is in early development and not ready for production data.
>
> - **Built**: implemented and tested (central foundations, agent channel, node enrolment and
>   certificates, inventory, definitions, Portainer, destinations, manual backups, copy of the
>   catalog and restore of an installation).
> - **In progress**: designed and being implemented (restore of a stack: the node side is built,
>   the central side is not; alerts).
> - **Planned**: described in the specification, not implemented yet (schedules, retention,
>   upgrades).
>
> A section without its own mark is built.

All names and addresses below are invented examples (`example.test`, RFC 5737 addresses,
`node-example`). Replace them with your own.

## What you install

The central is one Docker Compose project, [`deploy/central/compose.yaml`](../deploy/central/compose.yaml),
with two services:

| Service | Role | Image |
| --- | --- | --- |
| `app` | Web interface, API under `/api/v1`, agent endpoints, database, certificate authority | `ferryway-central:dev`, built locally |
| `caddy` | Internal proxy of the agent port: mutual TLS with the nodes | `caddy:2.11.9` |

and two volumes:

| Volume | Holds |
| --- | --- |
| `data` | SQLite database, master key file (`master.key`), TLS files of the agent port and the secret shared with Caddy (`pki/agent-endpoint/`), copies of the database taken before schema migrations (`backups/`) |
| `caddy-data` | Caddy's own state |

The `data` volume holds everything that matters, including the master key in clear. Anyone who
can read it can decrypt every secret Ferryway stores. Protect the machine accordingly.

On each Docker node you later run one small agent container (`ferryway-agent`) with a state
volume (`ferryway-agent-state`). The agent finds every Compose project on the node and every
standalone container (started with `docker run` or from Portainer's container pages); both are
units you can protect (in progress, see the [user manual](manual.md#stacks-and-standalone-containers-in-progress)).

## Requirements

### The central machine

- **A dedicated VM or LXC container**, separate from the Docker nodes it protects. If a node is
  lost, the central is what restores it, so it must not live on one of them.
- **Docker Engine 26 or later with the Compose plugin.** The `caddy` service mounts a
  sub-directory of the `data` volume (`volume.subpath`), which needs Engine 26 or later. The
  project's end-to-end test runs on Docker Engine 29.10.
- **A checkout of the Ferryway repository.** Images are not published to a registry yet: you
  build them on your machine (see [Build the images](#build-the-images)).
- **An HTTPS reverse proxy of your own** in front of port 8080 (Caddy, nginx, Traefik, a
  firewall appliance: any that forwards `X-Forwarded-For` and `X-Forwarded-Proto`).
- **A stable name or address** that every node can reach on the agent port, for example
  `central.example.test` or `192.0.2.10`. It is written once in the setup wizard and cannot be
  changed later from the interface in this version.
- **A synchronised clock** (NTP). Certificates and two-factor codes depend on it.

No sizing figures are given yet: they depend on the backup features, which are planned.

### The Docker nodes

- Docker Engine 28 or later (the Nodes page marks older engines "Docker too old"), amd64 or
  arm64.
- Outbound access to the central's agent port. The central never connects to a node: nodes need
  no inbound port.
- A synchronised clock. The Nodes page warns when a node's clock differs from the central's by
  more than 60 seconds.

## Ports

| Port | Service | How to publish | Used by |
| --- | --- | --- | --- |
| 8080 | `app` | Only to your HTTPS reverse proxy | Browsers and scripts: web interface and API |
| 8443 | `caddy` | Directly to the nodes' network, **with no TLS-terminating proxy in front** | Agents: enrolment and command channel |
| 8081 | `app` | **Never.** Internal network `agent-endpoint` only (app and caddy) | Agent endpoints behind Caddy |

- Port 8443 carries mutual TLS: each node presents its own certificate, which must reach the
  central unchanged. A proxy that terminates TLS on this port breaks enrolment and the channel.
- The host side of the 8443 mapping must equal the **agent port** you enter in the setup wizard:
  the command shown to you for each node points at that port. To publish another port, set
  `FERRYWAY_AGENT_PORT` when you run Compose (see [Compose variables](#compose-variables)) and
  enter the same number in the wizard.
- Do not publish 8081 and do not attach other containers to the `agent-endpoint` network. The app
  also refuses requests on 8081 that lack the secret Caddy adds (`proxy.secret` in the `data`
  volume), but the network rule is the first line.
- Firewall suggestion: allow 8080 only from the reverse proxy, 8443 only from the nodes.

## Build the images

On the central machine, from the repository root:

```sh
./dev images
```

This builds `ferryway-central:dev` and `ferryway-agent:dev` locally. Only Docker and bash are
needed; toolchains run in containers.

The agent image must also exist on every node, because the command that installs the agent
starts `ferryway-agent:dev`. Until images are published, copy it over, for example through SSH:

```sh
docker save ferryway-agent:dev | ssh admin@node-example.example.test docker load
```

`docker save` writes the image as a tar archive to standard output and `docker load` reads one
from standard input (<https://docs.docker.com/reference/cli/docker/image/save/>,
<https://docs.docker.com/reference/cli/docker/image/load/>). Build the agent image on a machine
of the same architecture as the node.

If you push the agent image to a registry of your own instead, change the image name the central
puts in the command: there is no page for it yet, only the API endpoint
`PATCH /api/v1/settings/nodes` with `{"agent_image": "registry.example.test/ferryway-agent:dev"}`
(administrator, with a fresh two-factor code in the `X-Ferryway-Totp` header).

## Configuration

What the central needs before it starts is passed as environment variables. Everything else is
set in the interface and stored in the database.

### Environment variables of the `app` service

| Variable | Default | Meaning |
| --- | --- | --- |
| `FERRYWAY_TRUSTED_PROXIES` | `127.0.0.1,::1` (`compose.yaml` sets the example `192.0.2.5`) | **Set this.** Comma-separated addresses or CIDR networks of your reverse proxy, or `*`. `X-Forwarded-For` and `X-Forwarded-Proto` are believed only from these peers; the client address shown in the audit log and used for the per-client sign-in limits comes from there. |
| `FERRYWAY_DATA_DIR` | `/data` | Data directory (the `data` volume). Created with mode 0700. |
| `FERRYWAY_DATABASE_URL` | SQLite file `ferryway.sqlite` in the data directory | Database URL. `sqlite://`, `postgres://` and `postgresql://` URLs are accepted. It may contain a password: keep it out of shared files. |
| `FERRYWAY_MASTER_KEY_FILE` | `master.key` in the data directory | Path of the master key file. The central refuses to start if the file is readable by group or others. |
| `FERRYWAY_WEB_DIR` | `/opt/ferryway/web` (set by the image) | Built web interface served by the central. Unset: no pages are served, only the API. Set but without `index.html`: the central refuses to start. Leave the image's value. |
| `FERRYWAY_COOKIE_SECURE` | `true` | Marks the session cookie `Secure`. Leave it on; `false` is only for tests without HTTPS. |

Advanced, leave as they are with this Compose file (the Caddyfile and health check assume the
defaults): `FERRYWAY_LISTEN_HOST` (`0.0.0.0`), `FERRYWAY_LISTEN_PORT` (`8080`),
`FERRYWAY_AGENT_LISTEN_HOST` (`0.0.0.0`), `FERRYWAY_AGENT_LISTEN_PORT` (`8081`),
`FERRYWAY_CADDY_ADMIN_SOCKET` (`pki/agent-endpoint/caddy-admin.sock` in the data directory). The
`caddy` service reads `FERRYWAY_AGENT_UPSTREAM`; do not change it.

**PostgreSQL** (optional). SQLite needs nothing more. To use PostgreSQL, run it yourself (the
Compose file has no database service) and set `FERRYWAY_DATABASE_URL`, for example
`postgresql://ferryway:<password>@db.example.test:5432/ferryway`. Before a schema migration the
central copies a SQLite database automatically; with PostgreSQL it only logs a warning, so take
your own dump before upgrading.

### Compose variables

These are read by Compose when it parses `compose.yaml`, not by the application. Set them in the
shell or in a file passed with `docker compose --env-file`.

| Variable | Default | Meaning |
| --- | --- | --- |
| `FERRYWAY_AGENT_PORT` | `8443` | Host port published for the agent port. Must equal the agent port entered in the setup wizard. |
| `FERRYWAY_CENTRAL_IMAGE` | `ferryway-central:dev` | Image of the `app` service. |

### Your settings without editing the repository

Keep your values in a separate file so that `compose.yaml` stays as shipped. Compose merges
several files given with `-f`, later files overriding earlier ones
(<https://docs.docker.com/compose/how-tos/multiple-compose-files/merge/>; checked with Compose
5.8.0: the override's value wins, and `./Caddyfile` still resolves next to `compose.yaml`). Example
`/srv/ferryway/compose.site.yaml`:

```yaml
services:
  app:
    environment:
      FERRYWAY_TRUSTED_PROXIES: 192.0.2.5
```

Then always run Compose with both files:

```sh
docker compose -f deploy/central/compose.yaml -f /srv/ferryway/compose.site.yaml up -d
```

The examples below shorten this to `docker compose ...`.

## Reverse proxy for the web interface

Put your HTTPS reverse proxy in front of port 8080 before you sign in for the first time:

- **HTTPS is required to sign in.** The session cookie is marked `Secure`, and browsers do not
  let a plain `http:` site set such a cookie (except on `localhost`; see
  <https://developer.mozilla.org/en-US/docs/Web/HTTP/Reference/Headers/Set-Cookie>). Over plain
  HTTP the setup wizard works, but sign-in does not. The wizard also sends the administrator's
  password, its two-factor key and the master key, so run it over HTTPS too.
- The proxy must send `X-Forwarded-For` and `X-Forwarded-Proto`.
- List the address the central sees for the proxy in `FERRYWAY_TRUSTED_PROXIES`. If it is
  wrong, every client looks like the proxy: they share one sign-in failure limit and the audit
  log shows the proxy's address. The central then logs, once per address:

  ```text
  request from 198.51.100.7 carries X-Forwarded-For, but 198.51.100.7 is not in FERRYWAY_TRUSTED_PROXIES: ...
  ```

  Add the address named there (or its network) and restart the `app` service. Do not use `*`
  unless nothing but the proxy can reach port 8080.
- Live updates over a WebSocket on the same port are planned; allowing WebSocket upgrades on the
  proxy now saves a change later.

## First start

```sh
docker compose ... up -d
docker compose ... logs app | grep 'Setup code'
```

- `app` starts first; `caddy` starts once `app` reports healthy. Before setup is finished, the
  agent port serves throw-away certificates so that Caddy can start.
- While no administrator exists, the central is in setup mode and prints a **setup code** to its
  log, once, as a warning line `Setup code: XXXX-XXXX-...`. It proves that the person running the
  wizard can read the server's log. It is the only secret Ferryway ever writes to a log.
- Each restart prints a new code and the old one stops working. After 5 wrong codes from one
  client within 15 minutes (or 100 in total) the wizard refuses further attempts for a while; the
  correct code is still accepted.

## The setup wizard

Open the address of your reverse proxy, for example `https://ferryway.example.test/`. While setup
is not finished, every page leads to the wizard. It has seven steps; if it is interrupted, it
continues from the same step once the setup code is entered again (a restart prints a new code).

1. **Setup code.** Paste the code from the log. To rebuild a lost central instead, choose
   "Restore an existing installation" here: see the [recovery guide](recovery.md).
2. **Administrator.** Username (letters, digits, `.`, `_`, `@`, `-`, no spaces; case does not
   matter at sign-in) and a password of at least 12 characters. A sentence of several words works
   well.
3. **Two-factor sign-in.** Scan the QR code with an authenticator app (or type the key shown),
   then enter the 6-digit code. Two-factor sign-in is mandatory for every account.
4. **Recovery codes.** Ten one-time codes for signing in without the authenticator. Shown only
   now: copy or download them and store them away from your phone.
5. **Master key.** See [Save the master key](#save-the-master-key).
6. **Settings.** Written once:
   - **Address for agents**: host name or IP address the nodes connect to, without `https://`,
     port or path (for example `central.example.test` or `192.0.2.10`).
   - **Agent port**: the host port that publishes Caddy's 8443 (default 8443).
   - **Time zone**: used for schedules and the maintenance window (planned features).
   - **Default language**: English or Italian, for new users and notifications.

   The address and port cannot be changed from the interface afterwards in this version: choose a
   name that will stay.
7. **Finish.** Creates the private certificate authority that identifies the agents, closes
   setup mode (the setup code stops working) and records the installation in the audit log. Then
   sign in with the administrator account.

The specification also has the wizard offer the first destination and the first node; in this
version you add them afterwards, from the Destinations and Nodes pages.

## Save the master key

The master key is 256 random bits, shown as 13 groups of characters. Every secret Ferryway stores
and, later, every backup is protected with keys derived from it.

- **It is shown once.** Copy it into a password manager or write it on paper kept somewhere safe,
  outside Ferryway and away from the central machine.
- The wizard then asks you to type back two of its groups from your saved copy, to check it.
- Without the master key and without the central, nobody can read the backups, including you.
  With the master key and access to a destination, everything can be rebuilt: see the
  [recovery guide](recovery.md). The offline tool [`tools/recover`](../tools/recover/README.md)
  derives the repository and catalog passwords from it.
- On the central the key lives in `master.key` in the `data` volume (mode 0600). If you lost the
  text before saving it, the wizard explains how to read it from that file, or how to delete the
  file and create a new key; this is possible only until setup is finished.

More advice: [security.md, "Protect the master key"](security.md#protect-the-master-key).

## Add a node with the pasted command

Before you start, make sure the agent image is on the node (see
[Build the images](#build-the-images)) and that the node can reach the agent port.

1. Sign in as an administrator and open **Nodes → Add node**.
2. Enter a **node name** (1 to 64 characters: letters, digits, `.`, `_`, `-`; for example
   `node-example`). It must be unique.
3. Choose **Command to paste on the node** and click **Create command**. Confirm with a fresh
   code from your authenticator app.
4. Ferryway shows a `docker run` command, valid for **15 minutes** and for **one node only**.
   Open a shell on the Docker host as a user allowed to run Docker, paste it and run it. It has
   this shape (placeholders in angle brackets):

   ```sh
   docker run -d --name ferryway-agent --restart unless-stopped --read-only \
     --security-opt no-new-privileges --cap-drop ALL --label io.ferryway.component=agent \
     -v /var/run/docker.sock:/var/run/docker.sock -v ferryway-agent-state:/state \
     -e FERRYWAY_CENTRAL_URL=https://central.example.test:8443 \
     -e FERRYWAY_ENROLL_TOKEN=<one-time token> \
     -e FERRYWAY_CA_FINGERPRINT=<CA fingerprint> \
     ferryway-agent:dev
   ```

   The token is a one-time secret: do not share the command or keep it in scripts. The label
   `io.ferryway.component=agent` keeps the agent's own container out of the node's inventory
   (every container with an `io.ferryway.component` label is left out); keep it if you adapt
   the command.
5. Keep the window open. It shows "connected" as soon as the agent opens its channel, with the
   agent and Docker versions.

What happens: the agent checks that the central presents the certificate authority with the
pinned fingerprint and sends nothing before that check passes; it creates its private key on the
node (the key never leaves it), exchanges the token for a 90-day certificate and from then on
connects with that certificate only. Certificates renew automatically over the channel.

The agent container has no published port, a read-only root filesystem and no Linux
capabilities. It runs as root because it must open the Docker socket; access to that socket is
equivalent to root on the node (<https://docs.docker.com/engine/security/>), which is why the
agent only runs a closed list of fixed operations.

If something goes wrong:

- **The command expired** (15 minutes passed): create a new one. Creating a new command for the
  same name ends the earlier unused one.
- **The token was refused although the command was fresh**: the token works exactly once. If a
  first attempt reached the central but its answer was lost, the agent logs that the first
  attempt may have succeeded. Revoke and delete that node, then add it again.
- **The agent cannot connect**: check that the node reaches the address and port entered in the
  wizard, that the host side of the port mapping matches it, and that no TLS-terminating proxy
  sits in front of the agent port. The agent's log: `docker logs ferryway-agent`.

### Add a node through Portainer (in progress)

On nodes managed by Portainer, the central will create the agent container through the Portainer
API instead of showing a command: register the Portainer instance in **Settings → Portainer**,
then in **Nodes → Add node** choose the instance, an environment (Docker environments of type
"local socket / Docker API" or "Portainer Agent" that are up and not yet linked) and a name. The
central pulls the agent image on that environment, creates and starts the container with the
same settings as the command above, and links the node to the environment by its Docker engine
ID. Because Portainer pulls the image on the environment, the agent image must be in a registry
that environment can reach (the `docker save` route above does not apply). Supported Portainer
versions: 2.39.x and 2.45.x. Edge and Kubernetes environments are not
supported. Details: [user manual, Portainer](manual.md#portainer-in-progress).

## Remove a node

Removing a node takes two steps, each confirmed by typing the node name and a fresh
authenticator code.

1. **Revoke** (Nodes page, **Revoke**). The agent channel closes at once and the node's
   certificate stops working. The node cannot reconnect; to use the host again, add it as a new
   node. The agent keeps retrying every 10 minutes, so Ferryway shows the command that removes it
   from the host:

   ```sh
   docker rm -f ferryway-agent && docker volume rm ferryway-agent-state
   ```

2. **Delete** (only for a revoked node). The node disappears from the list, its history is kept
   and its name becomes free. The removal command is shown again.

For a node linked to Portainer, the central will offer to remove the agent container and its
state volume through Portainer (in progress).

## Node settings (API only)

Two settings have no page yet; administrators read them with `GET /api/v1/settings/nodes` and
change them with `PATCH /api/v1/settings/nodes` (fresh authenticator code required):

| Setting | Default | Meaning |
| --- | --- | --- |
| `agent_image` | `ferryway-agent:dev` | Image name put in the enrolment command |
| `cert_lifetime_seconds` | 90 days | Lifetime of node certificates issued from now on; at most 90 days |

## Upgrades (planned)

There is no supported upgrade procedure yet. What already exists:

- At startup the central applies database schema migrations by itself. With SQLite it first
  copies the database to `backups/ferryway-<time>-<revision>.sqlite` in the `data` volume (these
  copies are never deleted automatically). With PostgreSQL it does not copy anything.
- The central accepts agents speaking the current and the previous protocol version. Update the
  central first, then the agents. The Nodes page marks agents to update.

Planned: one version number for central, agent and interface, and agent updates done by the
central on Portainer nodes.

## Backing up the central

The central protects itself with an encrypted copy of its catalog (nodes, stacks, schedules,
destinations, copies, definitions, users, settings, certificate authority) on every destination,
and "Restore an existing installation" in the setup wizard rebuilds a lost central from it with
the master key: see the [recovery guide](recovery.md). The copy is written to every enabled
destination a few minutes after each configuration change; **Copy now** in the "Catalog copy"
panel of the Settings page starts one at once.

Keep the master key saved outside Ferryway. The `data` volume holds the whole state;
if you copy it, treat the copy like the master key itself, since it contains the key file.

## Troubleshooting

| Symptom | Likely cause |
| --- | --- |
| Sign-in fails or returns to the sign-in page over `http://` | The session cookie needs HTTPS: go through your reverse proxy |
| Audit log shows the proxy's address for every user | `FERRYWAY_TRUSTED_PROXIES` does not match the proxy: look for the warning in `docker compose ... logs app` |
| `caddy` does not start | `app` is not healthy yet (see its log), or Docker Engine is older than 26 (volume sub-path) |
| Nodes cannot connect | Wrong address or port in the wizard, port mapping different from the agent port, firewall, or a TLS-terminating proxy in front of 8443 |
| "Clock out of sync" on a node | Synchronise the node's clock (NTP) |
| "Setup code not accepted" | A restart printed a new code: copy the latest one from the log |
