# Installation guide

How to install the Ferryway central with Docker Compose, finish the setup wizard, save the
master key, sign in, connect your Docker nodes, upgrade and uninstall. For day-to-day use, see
the [user manual](manual/README.md).

> **Early version.** Ferryway is young. Keep another backup of data you cannot afford to lose.

All names and addresses below are invented examples (`example.test`, the documentation
addresses `192.0.2.x`, `node-example`). Replace them with your own.

## What you install

**On the central machine**, one Docker Compose project,
[`deploy/central/compose.yaml`](../deploy/central/compose.yaml), with two services:

| Service | Role | Image |
| --- | --- | --- |
| `app` | Web interface, API under `/api/v1`, agent endpoints, scheduler, database, certificate authority, one `rclone serve restic` process per destination | `ferryway-central`, published or built locally |
| `caddy` | Proxy of the agent port: checks the nodes' client certificates (mutual TLS) and passes commands and backup data to the app and to rclone | `caddy:2.11.9` |

and four volumes:

| Volume | Holds |
| --- | --- |
| `data` | The SQLite database, the master key file `master.key`, the TLS files of the agent port (`pki/agent-endpoint/`), copies of the database taken before schema upgrades (`backups/`) |
| `caddy-data` | Caddy's own state |
| `rclone-sockets` | The sockets of the rclone processes, shared by `app` and `caddy` |
| `restic-cache` | restic's cache for the central's own maintenance work |

The `data` volume holds the master key in clear. Anyone who can read it can decrypt every
secret Ferryway stores and every backup. Protect the machine accordingly.

**On each Docker node**, one small agent container, `ferryway-agent`, with a state volume,
`ferryway-agent-state` (its private key, certificate and operation journal). During a backup or
a restore the agent also starts a short-lived service container that runs restic.

## Requirements

### The central machine

- **A dedicated VM or LXC container**, separate from the Docker nodes it protects. If a node is
  lost, the central is what restores it, so it must not run on one of them.
- **Docker Engine 28 or later (API 1.48) with the Compose plugin.**
- **A checkout of the Ferryway repository** and bash, to build the images.
- **An HTTPS reverse proxy of your own** in front of port 8080 (Caddy, nginx, Traefik, a
  firewall appliance: any that sends `X-Forwarded-For` and `X-Forwarded-Proto`).
- **A stable name or address** that every node can reach on the agent port, for example
  `central.example.test` or `192.0.2.10`. You enter it once in the setup wizard and cannot
  change it from the interface afterwards.
- **A synchronised clock** (NTP). Certificates and two-factor codes depend on it.
- **Access to the backup destinations** (NAS folder, SMB share, SFTP or FTP server, S3 bucket):
  only the central talks to them.

No sizing figures are given yet. The central does not hold backup data: it passes it through
to the destination.

### The Docker nodes

- Docker Engine 28 or later (API 1.48), amd64 or arm64. The Nodes page marks older engines
  "Docker too old".
- Outbound access to the central's agent port. The central never connects to a node: nodes
  need no inbound port.
- A synchronised clock. The Nodes page warns when a node's clock differs from the central's by
  more than 60 seconds.

## Ports

| Port | Service | How to publish | Used by |
| --- | --- | --- | --- |
| 8080 | `app` | Only to your HTTPS reverse proxy | Browsers and scripts: web interface and API |
| 8443 | `caddy` | Directly to the nodes' network, **with no TLS-terminating proxy in front** | Agents: enrolment, command channel, backup and restore data |
| 8081 | `app` | **Never.** Internal network `agent-endpoint` only | Agent endpoints behind Caddy |

- Port 8443 carries mutual TLS: each node presents its own certificate, which must reach the
  central unchanged. A proxy that terminates TLS on this port breaks enrolment, the channel and
  the data path.
- The host side of the 8443 mapping must equal the **agent port** you enter in the setup
  wizard, because the command shown for each node points at that port. To publish another port,
  set `FERRYWAY_AGENT_PORT` when you run Compose (see [Compose variables](#compose-variables))
  and enter the same number in the wizard.
- Do not publish 8081 and do not attach other containers to the `agent-endpoint` network. The
  app also refuses requests on 8081 that lack the secret Caddy adds, but the network rule comes
  first.
- Firewall suggestion: allow 8080 only from the reverse proxy and 8443 only from the nodes.

## Get the images

### Published images

Every version is published for amd64 and arm64 on GitHub's registry. The simplest way is the
[`compose.yaml`](../compose.yaml) in the root of the repository: one file, with the images of the last
version and optional variables listed at the top.

```sh
curl -fLO https://raw.githubusercontent.com/gaep90/Ferryway/main/compose.yaml
docker compose up -d
```

In Portainer, add a stack with **Repository**, address `https://github.com/gaep90/Ferryway`, path
`compose.yaml`. Leave the automatic updates off, or a new version arrives without your decision: keep
the reference on a version, or a copy of the file in a repository of your own.

With a checkout of the repository there is also `deploy/central/compose.yaml`, which the rest of this
guide uses; both name the project `ferryway` and use the same volumes. Choose the version, with no
`latest`, so that an upgrade is always your decision:

```sh
export FERRYWAY_CENTRAL_IMAGE=ghcr.io/gaep90/ferryway-central:0.4.1
docker compose -f deploy/central/compose.yaml pull
docker compose -f deploy/central/compose.yaml up -d --no-build
```

Keep the variable in a file passed with `--env-file` (see
[Compose variables](#compose-variables)), or the next `up` goes back to the local image. A
published central puts the agent image of its own version in the install command, and the nodes
pull it by themselves.

### Build them yourself

On the central machine, from the repository root:

```sh
./dev images
```

This builds `ferryway-central:dev` and `ferryway-agent:dev`. Only Docker and bash are needed;
the toolchains run in containers.

The agent image must also exist on every node, because the command that installs the agent
starts `ferryway-agent:dev`. Copy it over, for example through SSH:

```sh
docker save ferryway-agent:dev | ssh admin@node-example.example.test docker load
```

`docker save` writes the image as a tar archive to standard output and `docker load` reads it
from standard input. Build the agent image on a machine of the same architecture as the node.

If you push the agent image to a registry of your own instead, change the image name the central
puts in the command (see [Node settings](#node-settings-api-only)). Nodes added through
Portainer need such a registry: Portainer pulls the image on the node.

## Configuration

What the central needs before it starts is passed as environment variables of the `app`
service. Everything else is set in the web interface and stored in the database.

### Environment variables of the `app` service

| Variable | Default | Meaning |
| --- | --- | --- |
| `FERRYWAY_TRUSTED_PROXIES` | `127.0.0.1,::1` (`compose.yaml` sets the example `192.0.2.5`) | **Set this.** Comma-separated addresses or CIDR networks of your reverse proxy, or `*`. `X-Forwarded-For` and `X-Forwarded-Proto` are believed only from these peers; the client address in the audit log and in the per-client sign-in limits comes from there. |
| `FERRYWAY_TELEMETRY_URL` | empty | Receiver of the optional telemetry, `https` only. Empty: telemetry cannot be switched on. Even with an address it stays off until an administrator switches it on in Settings. |
| `FERRYWAY_DATA_DIR` | `/data` | Data directory (the `data` volume). |
| `FERRYWAY_DATABASE_URL` | SQLite file `ferryway.sqlite` in the data directory | Database URL. `sqlite://`, `postgres://` and `postgresql://` URLs are accepted. It may contain a password: keep it out of shared files. |
| `FERRYWAY_MASTER_KEY_FILE` | `master.key` in the data directory | Path of the master key file. The central refuses to start if the file is readable by group or others. |
| `FERRYWAY_AGENT_HOST`, `FERRYWAY_AGENT_PORT` | empty, `8443` | Address and port the setup wizard proposes for the agents. Without a host it proposes the address open in the browser. |
| `FERRYWAY_WEB_DIR` | set by the image | Built web interface served by the central. Leave the image's value. |
| `FERRYWAY_COOKIE_SECURE` | `true` | Marks the session cookie `Secure`. Leave it on; `false` is only for tests without HTTPS. |

Leave the other `FERRYWAY_*` variables of the application (listen addresses and ports, socket
and cache paths) as they are: the Caddyfile, the health check and the volumes assume their
defaults. The `caddy` service reads `FERRYWAY_AGENT_UPSTREAM`; do not change it.

**PostgreSQL** (optional). SQLite needs nothing more. To use PostgreSQL, run it yourself (the
Compose file has no database service) and set `FERRYWAY_DATABASE_URL`, for example
`postgresql://ferryway:<password>@db.example.test:5432/ferryway`. Before a schema upgrade the
central copies a SQLite database by itself; with PostgreSQL it only logs a warning, so take your
own dump before upgrading.

### Compose variables

These are read by Compose when it parses `compose.yaml`, not by the application. Set them in the
shell or in a file passed with `docker compose --env-file`.

| Variable | Default | Meaning |
| --- | --- | --- |
| `FERRYWAY_AGENT_PORT` | `8443` | Host port published for the agent port. Must equal the agent port entered in the setup wizard. |
| `FERRYWAY_CENTRAL_IMAGE` | `ferryway-central:dev` | Image of the `app` service. |

### Your settings without editing the repository

Keep your values in a separate file so that `compose.yaml` stays as shipped. Compose merges
several files given with `-f`, later files overriding earlier ones. Example
`/srv/ferryway/compose.site.yaml`:

```yaml
services:
  app:
    environment:
      FERRYWAY_TRUSTED_PROXIES: 192.0.2.5
    volumes:
      # A local destination: a folder of this host, bound in at the same path.
      # The path inside the container is the one you enter on the Destinations page.
      - /srv/ferryway-backup:/srv/ferryway-backup
```

Then always run Compose with both files:

```sh
docker compose -f deploy/central/compose.yaml -f /srv/ferryway/compose.site.yaml up -d
```

The examples below shorten this to `docker compose ...`.

### Local folders as destinations

A destination of type **Local folder** is a path inside the `app` container. The provided compose
file mounts the volume `backup` at `/srv/ferryway-backup`, the path the web interface proposes. To
use a folder of the host instead, bind it in, as in the example above, before you add the
destination: a path without a volume or a folder behind it is refused, because the copies would go
away with the container. The app runs as user and group `10001`, so that user
must be able to write the folder: `chown 10001:10001 /srv/ferryway-backup` on the host. A named
volume mounted at `/srv/ferryway-backup` needs no `chown` (from 0.4.0): Docker gives a new volume the owner
that folder has in the image. NFS, SMB, SFTP, FTP/FTPS and S3 destinations need no mount: the
central connects to them itself.

## Reverse proxy for the web interface

Put your HTTPS reverse proxy in front of port 8080 before you sign in for the first time:

- **HTTPS is required to sign in.** The session cookie is marked `Secure`, and browsers do not
  let a plain `http:` site set such a cookie (except on `localhost`). Over plain HTTP the setup
  wizard works, but sign-in does not. The wizard also carries the administrator's password, the
  two-factor key and the master key, so run it over HTTPS too.
- The proxy must send `X-Forwarded-For` and `X-Forwarded-Proto`.
- List the address the central sees for the proxy in `FERRYWAY_TRUSTED_PROXIES`. If it is
  wrong, every client looks like the proxy: they share one sign-in failure limit and the audit
  log shows the proxy's address. The central then logs, once per address:

  ```text
  request from 198.51.100.7 carries X-Forwarded-For, but 198.51.100.7 is not in FERRYWAY_TRUSTED_PROXIES: ...
  ```

  Add the address named there (or its network) and restart the `app` service. Do not use `*`
  unless nothing but the proxy can reach port 8080.

## First start

```sh
docker compose ... up -d
docker compose ... logs app | grep 'Setup code'
```

- `app` starts first; `caddy` starts once `app` reports healthy.
- While no administrator exists, the central is in setup mode and prints a **setup code** to its
  log as a warning line `Setup code: XXXX-XXXX-...`. It proves that the person running the
  wizard can read the server's log. It is the only secret Ferryway ever writes to a log.
- Each restart prints a new code and the old one stops working. After 5 wrong codes from one
  client within 15 minutes the wizard refuses further attempts for a while.

## The setup wizard

Open the address of your reverse proxy, for example `https://ferryway.example.test/`. While setup
is not finished, every page leads to the wizard. It has seven steps; if it is interrupted, it
continues from the same step once the setup code is entered again.

1. **Setup code.** Paste the code from the log. To rebuild a lost central instead, choose
   **Restore an existing installation** here: see
   [Catalog copy and recovery](manual/recovery.md).
2. **Administrator.** Username (letters, digits, `.`, `_`, `@`, `-`, no spaces; case does not
   matter at sign-in) and a password of at least 12 characters.
3. **Two-factor sign-in.** Scan the QR code with an authenticator app (or type the key shown),
   then enter the 6-digit code. Two-factor sign-in is mandatory for every account.
4. **Recovery codes.** Ten one-time codes for signing in without the authenticator. They are
   shown only now: copy or download them and store them away from your phone.
5. **Master key.** See [Save the master key](#save-the-master-key).
6. **Settings.** Written once:
   - **Address for agents**: host name or IP address the nodes connect to, without `https://`,
     port or path (for example `central.example.test` or `192.0.2.10`).
   - **Agent port**: the host port that publishes Caddy's 8443 (default 8443).
   - **Time zone**: the installation time zone, used by default for backup schedules and for the
     maintenance window.
   - **Default language**: English or Italian, for new users and notifications.

   The address and the port cannot be changed from the interface afterwards: agents check the
   central's certificate against that name. Choose a name that will stay.
7. **Finish.** Creates the private certificate authority that identifies the agents, closes
   setup mode (the setup code stops working) and records the installation in the audit log.

## Save the master key

The master key is 256 random bits, shown as 13 groups of 4 letters and digits. Every secret
Ferryway stores and every backup is protected with keys derived from it.

- **It is shown once.** Copy it into a password manager, download it as a text file or write it on paper
  kept somewhere safe, outside Ferryway and away from the central machine. The file holds the key in
  clear: do not leave it among your downloads.
- The wizard then asks you to type back two of its groups from your saved copy.
- Without the master key and without the central, nobody can read the backups, including you.
  With the master key and access to one destination, everything can be rebuilt: see
  [Catalog copy and recovery](manual/recovery.md).
- On the central the key lives in `master.key` in the `data` volume (mode 0600). If you lost the
  text before saving it, the wizard explains how to read it from that file, or how to delete the
  file and create a new key; this is possible only until setup is finished.
- Keep two copies, at least one of them offline. A copy of the `data` volume contains the key
  file: treat such a copy like the key itself.

## First sign-in

1. Sign in with the administrator's username and password, then the 6-digit code from your
   authenticator app (or **Use a recovery code instead**).
2. Create a second administrator on the **Users** page, so that one can reset the other's
   two-factor sign-in if a phone is lost. See [Users and access](manual/users-and-access.md).
3. Add a destination on the **Destinations** page: see [Destinations](manual/destinations.md).
   Ferryway writes its catalog copy there a few minutes later.

## Add a node with the pasted command

Before you start, make sure the agent image is on the node (see
[Get the images](#get-the-images)) and that the node can reach the agent port.

1. Open **Nodes → Add node**.
2. Enter a **node name** (1 to 64 characters: letters, digits, `.`, `_`, `-`; for example
   `node-example`). It must be unique.
3. Choose **Command to paste on the node** and click **Create command**. For a node outside the
   network, see [Nodes outside the network](#nodes-outside-the-network).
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
   `io.ferryway.component=agent` keeps the agent's own container out of the node's inventory;
   keep it if you adapt the command.
5. Keep the window open. It shows that the node is connected as soon as the agent opens its
   channel, with the agent and Docker versions.

What happens: the agent checks that the central presents the certificate authority with the
pinned fingerprint and sends nothing before that check passes. It creates its private key on the
node (the key never leaves it), exchanges the token for a 90-day certificate and from then on
connects with that certificate only. Certificates renew automatically over the channel.

The agent container has no published port, a read-only root filesystem and no Linux
capabilities. It runs as root because it must open the Docker socket. Access to that socket is
equivalent to root on the node, which is why the agent only runs a closed list of fixed
operations.

If something goes wrong:

- **The command expired** (15 minutes passed): create a new one. A new command for the same
  name ends the earlier unused one.
- **The token was refused although the command was fresh**: the token works exactly once. If a
  first attempt reached the central but its answer was lost, the agent logs that the first
  attempt may have succeeded. Revoke and delete that node, then add it again.
- **The agent cannot connect**: check that the node reaches the address and port entered in the
  wizard, that the host side of the port mapping matches it, and that no TLS-terminating proxy
  sits in front of the agent port. Read the agent's log with `docker logs ferryway-agent`.

## Add a node through Portainer

On hosts managed by Portainer, the central can create the agent container through the Portainer
API instead of showing a command.

1. Register the Portainer instance on the **Portainer** page, **Add instance**: a name, the
   address and its port if it has one (for example `portainer.example.test:9443`; HTTPS is tried
   first, and plain HTTP only after you accept it) and the
   API key of a Portainer administrator (in Portainer: My account, Access tokens). Choose how
   Ferryway checks Portainer's certificate: a public authority, your own authority, or **Trust
   the certificate Portainer presents** after comparing its fingerprint. The key is stored
   encrypted and never shown again.
2. Open **Nodes → Add node**: **Through Portainer** is already selected. Choose the instance and
   an environment; its name is proposed as the name of the node.
   Only Docker environments (API or socket, Portainer Agent, or Edge Agent) that are up and not
   already a node are listed. With an Edge Agent, **Outside the network** is proposed: that machine
   must reach the [public address for agents](#nodes-outside-the-network). Kubernetes and Edge
   Agents in asynchronous mode are not supported.
3. Click **Install agent**, read what will be created on the host and confirm. Portainer pulls the agent image on that
   environment and starts the container with the same settings as the command above, so the
   image must be in a registry that environment can reach. When the agent has connected, the window
   says so, and how to remove it.

Supported Portainer versions: 2.39 and 2.45. Portainer is optional: Ferryway uses it to read and
recreate stack definitions and to install agents. Backup data never goes through Portainer.

## Nodes outside the network

A node in another place calls the central from the internet. Give it a public name and choose
**Outside the network** when you add it (see [Nodes](manual/nodes.md#nodes-outside-the-network)).
The name must lead to the agent port (8443), in one of two ways:

- **A port of its own**: forward a port of the router to the agent port, and enter that port in
  Ferryway.
- **Port 443, shared with the sites of an nginx**: nginx reads the name each connection asks for,
  without opening it, and passes the agents' one on untouched. The configuration, with what to
  change in the sites and how to go back, is in
  [`deploy/nginx/agents-443.conf`](../deploy/nginx/agents-443.conf).

An ordinary `proxy_pass` site in nginx, or a service that shows a certificate of its own in front of
the name, does not work: agents prove who they are with a certificate, which has to reach the central.
Only the agent port needs to be reachable from outside, never the web interface.

## Remove a node

Removing a node takes two steps, each confirmed by typing the node name and a fresh code.

1. **Revoke** (Nodes page, **Revoke**). The agent channel closes at once and the node's
   certificate stops working. The node cannot reconnect; to use the host again, add it as a new
   node. The agent keeps retrying every 10 minutes, so Ferryway shows the command that removes it
   from the host:

   ```sh
   docker rm -f ferryway-agent && docker volume rm ferryway-agent-state
   ```

2. **Delete** (only for a revoked node). The node disappears from the list, its history is kept
   and its name becomes free. The removal command is shown again. For a node linked to
   Portainer you can tick **Also remove the agent container and its state volume through
   Portainer**.

Removing a node removes nothing else from the host: stacks, volumes and backups stay.

## Node settings (API only)

Two of these settings have no page: `agent_image` and `cert_lifetime_seconds`. Administrators read
them with `GET /api/v1/settings/nodes` and change them with `PATCH /api/v1/settings/nodes`, signed
in, with the header `X-Requested-With: ferryway`. Another `agent_image` also needs a current
authenticator code in the header `X-Ferryway-Totp`: every node installs that image.

| Setting | Default | Meaning |
| --- | --- | --- |
| `agent_image` | `ferryway-agent:dev`; in a published central, the agent of its version | Image name put in the install command and used by the agent updates, for example `registry.example.test/ferryway-agent:dev` |
| `agent_auto_update` | `true` | Agents older than the central update by themselves |
| `cert_lifetime_seconds` | 90 days | Lifetime of node certificates issued from now on; at most 90 days |

## Upgrades

From one version to the next, 0.1.0 included:

1. **Back up first.** Make sure the last catalog copy is recent (**Data protection → Catalog copy →
   Copy now**). With PostgreSQL, take a dump of the database.
2. **Update the central first.** Check out the new version of the repository, change the version
   in `FERRYWAY_CENTRAL_IMAGE` (or run `./dev images` if you build them), then
   `docker compose ... up -d`. At startup the central applies the database schema changes by itself. With SQLite it first copies the database to
   `backups/ferryway-<time>-<revision>.sqlite` in the `data` volume; these copies are never
   deleted automatically. With PostgreSQL it copies nothing.
3. **Then the agents.** This version speaks one protocol version, the first, so every agent of
   this phase connects. The Nodes page marks an agent **Agent to update** only when it speaks
   an older protocol version than the central. An agent from an older build that speaks the
   same protocol is not marked, but it may not know newer operations: those fail with a
   message that the agent is too old (Activity or Restore page). Agents later than 0.2.0 update by
   themselves after the central (see [Agent updates](manual/nodes.md#agent-updates)). Agents up to
   0.2.0 are updated by hand once more, and so is an agent that cannot update itself:
   1. Copy the new image to the node and wait until no backup or restore runs on it (Activity
      page).
   2. Remove only the container, keeping its state volume: `docker rm -f ferryway-agent`.
   3. Start it again with the same `docker run` line as at installation (see
      [Add a node with the pasted command](#add-a-node-with-the-pasted-command)), with the new
      image name and without the `FERRYWAY_ENROLL_TOKEN` line. Keep every other option: the
      Docker socket, the state volume, `--read-only`, `--cap-drop ALL`, `no-new-privileges`,
      the restart policy, the `io.ferryway.component=agent` label and the same
      `FERRYWAY_CENTRAL_URL` (`https://<address for agents>:<agent port>`).
      `FERRYWAY_CA_FINGERPRINT` can be left out for an enrolled node; if you give it, it must be
      the one used at installation, or the agent refuses to start. For example:

      ```sh
      docker rm -f ferryway-agent
      docker run -d --name ferryway-agent --restart unless-stopped --read-only \
        --security-opt no-new-privileges --cap-drop ALL --label io.ferryway.component=agent \
        -v /var/run/docker.sock:/var/run/docker.sock -v ferryway-agent-state:/state \
        -e FERRYWAY_CENTRAL_URL=https://central.example.test:8443 \
        registry.example.test/ferryway-agent:<new version>
      ```

   The enrolment token is not needed again: the state volume holds the node's certificate.
   Never remove the state volume of an enrolled node.

## Backing up the central

The central protects itself with an encrypted copy of its catalog on every enabled destination,
written after every scheduled run and a few minutes after each configuration change. With that
copy and the master key, **Restore an existing installation** in the setup wizard rebuilds a
lost central. See [Catalog copy and recovery](manual/recovery.md).

Keep the master key saved outside Ferryway. The `data` volume holds the whole state; if you copy
it, treat the copy like the master key itself.

## Uninstall

**An agent.** Revoke and delete the node in Ferryway, then on the node:

```sh
docker rm -f ferryway-agent && docker volume rm ferryway-agent-state
```

Volumes created by a restore into new volumes are never deleted by Ferryway; remove them by hand
when you no longer need them.

**The central.** Remove the nodes first, as above. Then, on the central machine:

```sh
docker compose ... down       # stops and removes the containers; the volumes stay
docker compose ... down -v    # also deletes the volumes: database, master key file, certificate authority
```

`down -v` cannot be undone. Without the database and without the master key, the backups on the
destinations can no longer be read by anyone. Ferryway never deletes the data on your
destinations when it is uninstalled: remove the Ferryway folder there by hand (default
`ferryway/`) if you no longer need the backups. Finally remove the images with
`docker image rm ferryway-central:dev` (and `ferryway-agent:dev` on the nodes).

## Troubleshooting the installation

| Symptom | Likely cause |
| --- | --- |
| Sign-in fails or returns to the sign-in page over `http://` | The session cookie needs HTTPS: go through your reverse proxy |
| Audit log shows the proxy's address for every user | `FERRYWAY_TRUSTED_PROXIES` does not match the proxy: look for the warning in `docker compose ... logs app` |
| `caddy` does not start | `app` is not healthy yet (see its log) |
| Nodes cannot connect | Wrong address or port in the wizard, port mapping different from the agent port, firewall, or a TLS-terminating proxy in front of 8443 |
| "Clock out of sync" on a node | Synchronise the node's clock (NTP) |
| "Setup code not accepted" | A restart printed a new code: copy the latest one from the log |
| A local destination fails its test | The folder is not bound into the `app` container, or user `10001` cannot write it |

More in the manual's [troubleshooting page](manual/troubleshooting.md).
