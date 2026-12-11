# End-to-end tests

Real containers, no mocks: the central and Caddy from `deploy/central/compose.yaml`, real agent
containers started with the command the central shows or installed through Portainer CE. Only
Docker and bash are needed on the host.

```sh
./dev e2e      # API test: tests/e2e/run.py api   (about 15-16 minutes: stages 3-4 ~7, backup ~8)
./dev e2e-ui   # browser test: web/e2e/ui.spec.ts through tests/e2e/run.py ui (about 3 minutes)
FW_E2E_PART=stage4 ./dev e2e   # development only: skips the stage 3 checks
FW_E2E_PART=backup ./dev e2e   # development only: setup, then the backup checks (~8 minutes)
```

## How it runs

1. The central and agent images are built locally as `fw-e2e-<id>-central` and
   `fw-e2e-<id>-agent` (`./dev images` with test tags) and removed at the end.
2. A runner image `fw-e2e-<id>-runner` is built from `tests/e2e/Dockerfile`: `python:3.13-slim`
   (API test) or the official Playwright image (browser test, same version as
   `@playwright/test` in `web/package.json`), plus the Docker CLI and the Compose plugin.
3. The runner gets the host's Docker socket and the repository mounted at its host path (so
   Compose resolves the bind mounts of `compose.yaml`), starts project `fw-e2e-<id>` with
   `compose.e2e.yaml` on top, and joins the project network.
4. Agents never run on the host's engine: an agent inventories every container of its engine
   and reads the definitions of the stacks it finds, and other projects may run on the host.
   They run in node engines: privileged `docker:28.0.4-dind` containers (`fw-e2e-<id>-node`,
   and `fw-e2e-<id>-node2` in the API test) on the project network, Engine 28.0 being the
   oldest supported version. Images are copied in with `docker save | docker load`; everything
   inside an engine goes away with its container. The runner reaches an engine's API at
   `tcp://fw-e2e-<id>-node:2375` (inside the test network only).
5. Name resolution inside the engines: containers on an engine's user-defined network
   (`fw-e2e-agents`) use Docker's embedded DNS; containers on its default bridge (the agent
   container Portainer creates) get a copy of the engine's `resolv.conf` (Docker docs,
   "Networking overview", DNS services), whose only server is the loopback embedded DNS of the
   test network, so Docker falls back to public servers (observed on Engine 28.0.4:
   `8.8.8.8`, test names not found). They use the engine daemon's `--dns` server instead, a
   small UDP relay in the runner (`fwe2e.DnsRelay`) that forwards to the runner's own embedded
   DNS. With that `--dns` set, the embedded DNS of an engine's user-defined network did not
   resolve single-label names of the test network (observed, Engine 28.0.4) while dotted
   names worked, so the engines carry the dotted aliases `node.example.test` and
   `node2.example.test`.
6. Nothing is published on the host. Inside the network the app is `central.example.test:8080`
   and Caddy is `agent.example.test:8443` (the setup wizard stores that agent address, so the
   enrolment command works unchanged). The name `app` is not used in URLs: the `.app` top-level
   domain is on the HSTS preload list and Chromium would force HTTPS.
7. Agent containers run the shown `docker run` line with only these changes: it runs against
   the node engine (`docker -H`), container and state volume names get the `fw-e2e-<id>-`
   prefix, `--network fw-e2e-agents` and a `fw-e2e=<id>` label are added, and the default image
   `ferryway-agent:dev` is replaced by `fw-e2e-<id>-agent` (`fwe2e.py`,
   `Stack.adapt_command`). The socket mount is kept: it is the node engine's socket.
8. Portainer CE 2.45.5 runs in the node engine (its local-socket environment is that engine);
   in the API test a Portainer Agent of the same version runs in the second engine (agent
   environment), next to a registry (`registry:3.0.0`, `localhost:5000` inside that engine;
   registries on 127.0.0.0/8 need no TLS, `dockerd` reference, "Insecure registries")
   holding the agent image, because installation through Portainer pulls `nodes.agent_image`.
   The Portainer administrator password and API key are generated per run.
9. Teardown removes the node engines (with everything inside them), the Compose project with
   its volumes and networks, and the runner, central and agent images, also on failure;
   `./dev` repeats it as a safety net on exit or interrupt. Pinned public images
   (`docker:28.0.4-dind`, `busybox:1.37.0`, `registry:3.0.0`, `portainer/portainer-ce:2.45.5`,
   `portainer/agent:2.45.5`, and for the backup test `restic/restic:0.20.0` and
   `linuxserver/openssh-server:10.3_p1-r2-ls246`) are pulled once and kept, like the toolchain
   images.
10. The node engines keep `/run` on a tmpfs, as a real host does: the backup test kills a whole
    engine (power loss) and starts it again, and a `containerd.pid` left in `/run` could name a
    live process and stop the engine from starting (observed with Engine 28.0.4).
11. The local destination of the backup test is the named volume `<project>_backup`, bound in
    the app at `/srv/fw-e2e-backup` (`compose.e2e.yaml`; a one-shot `backup-owner` container
    gives it to uid 10001 first, since the app runs as that user on a read-only file system).

TOTP codes are computed in the tests (RFC 6238). The central accepts one step before and after
the current one and never a step already used, so the helpers wait for a fresh step when needed.

## What is checked

API test (`run.py api`): setup through the API; sign-in with password + TOTP; enrolment with the
shown command (agent without Linux capabilities), node connected with versions and Docker
reachable; the agent port refuses forged identities (no client certificate with forged
`X-Ferryway-*` headers -> 403, `/repo/*` -> 403, direct requests to the app's 8081 from another
container -> 403, the `agent-endpoint` network alias unreachable from outside it, a forged
`X-Ferryway-Client-Ip` replaced by the real address in the audit log); the same token again is
refused (agent idle, failure audited, no second node); revocation reaches the agent within 2 s
and a restarted revoked agent is refused; with a 120 s certificate lifetime the agent renews at
two thirds of it and stays connected; Caddy stopped and started after the first certificate
expired, the agent reconnects with the renewed certificate; a second renewal follows; one-time
secrets never appear in the logs of the app, Caddy and the agents.

Browser test (`run.py ui`): setup wizard, sign-in, Users and Audit pages, "Add node" with step-up,
the shown command run as a real agent, the node connected in the dialog and the list, the
interface switched to Italian, revoke and delete through the dialogs (removal command shown
after both).
Browser errors and 5xx answers fail the test.

Stage 4, API test (`stage4.py`), with invented secrets planted in a `.env`, an `env_file`, an
inline `environment` value, a `--password=` argument, a standalone container's environment, a
CIFS volume's options and a Portainer stack's environment:

- fixtures in the node engine: a Compose project (`fw-e2e-app`, started with Compose 5.8.0, the
  version in the agent image) with a `.env`, a relative bind folder, a named volume, the Docker
  socket and a `db` service; a standalone `docker run` container with a volume and a bind
  folder; a created container using the CIFS volume;
- inventory on request: stacks and kinds (`compose`, `container`), components, the socket bind
  locked as a system path, the CIFS volume locked as a network volume, the agents left out,
  the database flag;
- definitions: Compose files and `.env` saved (masked view), a second read creates no version;
  the clear view needs the step-up code and is audited; a comment-only edit gives a new version
  with drift `none`, a changed `.env` value and a real Compose change drift `newer` (source
  falls back to Docker), a moved folder drift `moved`; the standalone container's definition is
  its Docker description, its volume and image choices survive a new inventory, containers have
  no choice; an observer sees stacks and drift but gets 403 on every definition route;
- Portainer: instance registered with the pinned certificate (refused without step-up, the key
  never returned), environments matched by engine ID (the local-socket environment to the stage
  3 node), agent installed through Portainer in the agent environment (Engine 28) and enrolled,
  a Portainer stack matched and read from Portainer;
- every saved version of every stack viewed masked and compared with the previous one, then no
  planted secret, nor the Portainer key or password, in any API answer except the clear view,
  in the logs of the central, the proxy and the agents, or in the database file; the node
  deleted with its agent container and state volume removed through Portainer.

Browser test, stage 4 (same fixtures and Portainer server): Stacks page (kinds, database badge,
agent not listed), include/exclude switches of a bind folder and of the standalone container's
volume persist across reloads, the masked definition view, the clear view only after the
step-up dialog (cleared when leaving the tab), the Portainer instance form with the fetched
certificate fingerprint, and the local environment linked to the node.

Backup, API test (`backup.py`), stage 6 over the stage 5 data path, in two node engines of its
own (`bnode` with node-example-c, `bnode2` with node-example-d, 90-day certificates). Fixtures:
a Compose project `fw-e2e-bapp` (`db` with a healthcheck and a named volume, `web` depending on
it with a relative bind folder, known files in both) and a standalone container with a volume on
`bnode`, a standalone container with a volume on `bnode2`; no restart policy (after a node
restart only the agent may start them again) and a 1 s stop grace period. Destinations: a local
folder (the app's `/srv/fw-e2e-backup`) and SFTP (a `linuxserver/openssh-server` container on
the test network, host key pinned after the form test). The stacks' downtime limit is 1 minute,
the smallest the API takes: it is what ends a copy that cannot reach its repository (the agent's
repository-unreachable grace is 5 minutes and the central does not send another value).

"During the copy" is real: a `hashlimit` rule in the node engine's FORWARD chain drops what a
container sends to the agent port above 512 KiB/s, and 24 MiB of fresh random data are written
into the volume before every slowed copy (restic skips data it already has). Every wait is on
a condition (operation state or step, container state), never a fixed sleep.

- P4 (manual part): "back up now" -> `succeeded`, every agent step done, each container stopped
  once (Docker events) and running again, downtime recorded on the operation and the copy; the
  data snapshot (`/data`) and the metadata snapshot (`/ferryway`) share the `fw-op` tag and the
  node id as host; the manifest (`restic dump`) names the data snapshot and counts the files;
  the data snapshot restored with plain restic 0.20.0 (password derived from the master key as
  `ferryway-recover repo-password` does, checked against `testdata/key-derivation-vectors.json`)
  gives the same SHA-256 for every file of the volume and of the bind folder.
- P8, with node C's certificate through the agent port while its backup runs (positive control:
  `GET config` -> 200): DELETE of a snapshot, of a pack (both path forms), of `config` and of the
  repository, POST over an existing snapshot, pack or `config` -> 403/405; files unchanged.
- P9, both nodes copying: each node's `GET config` and `GET snapshots/` on the other's
  repository -> 403.
- P3 (data part): node D revoked during its copy -> its reads and writes (`data/`, `locks/`)
  -> 403, nothing written, channel closed; its agent still restarts its stack.
- P5: node C's agent and service container disconnected from the engine network during the
  copy -> the stack restarts by itself, the operation turns `unknown`, the agent reconnects and
  the outcome (`failed`, stack touched) arrives; one stop and one start per container (Docker
  events), one journal entry, one operation.
- P6: agent killed during the copy and started; then the node engine killed (power loss) and
  started -> the stack restarts when the agent starts, outcome `interrupted`, no service
  container left.
- P7: app and Caddy stopped during the copy -> the stack restarts; the central started again,
  the outcome arrives and the operation log is complete (seq 1..n without gaps).
- After the faults: a normal copy succeeds, plain `restic check` passes; the standalone
  container's copy on the SFTP destination restores with plain restic, same hashes.
- No operation ends with a step still running; repository passwords, node keys and the SFTP
  password never appear in an API answer (operation logs and audit log included) or a log, the
  master key and the one-time secrets never in a log.
