# End-to-end tests

Real containers, no mocks: the central and Caddy from `deploy/central/compose.yaml`, real agent
containers started with the command the central shows or installed through Portainer CE. Only
Docker and bash are needed on the host.

```sh
./dev e2e      # API test: tests/e2e/run.py api (about 45 minutes: stages 3-4, backup, rounds, restore, migration, recovery)
./dev e2e-ui   # browser test: web/e2e/ui.spec.ts through tests/e2e/run.py ui (about 5 minutes)
./dev e2e-agent-update  # agents update by themselves; a bad image brings the old agent back
./dev e2e-remote        # a node outside the network, behind nginx on 443; the line is cut
./dev e2e-upgrade  # an installation of the published 0.1.0 (FW_FROM) becomes this build
FW_E2E_PART=stage4 ./dev e2e   # development only: skips the stage 3 checks
FW_E2E_PART=backup ./dev e2e   # development only: setup, then backup, rounds and restore
FW_E2E_PART=rounds ./dev e2e   # development only: setup, P4 (manual), then the rounds only
FW_E2E_PART=restore ./dev e2e  # development only: setup, then the restore only
FW_E2E_PART=restore-test ./dev e2e # development only: setup, then the automatic restore test (restoretest.py)
FW_E2E_PART=migration ./dev e2e # development only: setup, then the migration only
FW_E2E_PART=routes ./dev e2e   # development only: of the migration, only the routes (routes.py)
FW_E2E_PART=portainer-backup ./dev e2e # development only: setup, then the backup of Portainer's configuration (portainer_backup.py)
FW_E2E_PART=recovery ./dev e2e # development only: setup, then the recovery only
FW_E2E_PART=portainer ./dev e2e   # the Portainer parts: stage 4 (P1), then setup and the restore (P13)
FW_PORTAINER_VERSION=2.39 FW_E2E_PART=portainer ./dev e2e   # the same on the 2.39.x line
```

Two Portainer lines are supported (2.45.x and 2.39.x), one pinned patch each in `fwportainer.py`
(2.45.5, the default, and 2.39.9, the latest 2.39 patch on Docker Hub, pushed 18 Nov 2026).
`FW_PORTAINER_VERSION` takes a line (`2.39`, `2.39.x`, `2.45`) or an exact tag; the server and the
Portainer Agent use the same version, and the run fails if the server reports another one.
`FW_E2E_PART=portainer` runs every check that uses Portainer (stage 4, and the restore with P12,
mode 2 and P13 with and without Portainer) in about 15 minutes; `./dev e2e-ui` honours
`FW_PORTAINER_VERSION` too.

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
8. Portainer CE 2.45.5 (or the version `FW_PORTAINER_VERSION` picks) runs in the node engine (its local-socket environment is that engine);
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
    the app at `/srv/ferryway-backup` (`compose.e2e.yaml`). The image holds that folder with the
    app's owner, so the volume can be written; the upgrade test starts from images without it and
    adds a one-shot `backup-owner` container (`compose.e2e-old.yaml`).
12. The rounds test runs a small HTTP listener in the runner (port 8099 on its address in the
    test network) as the rounds' heartbeat addresses; the app reaches it there.
13. The restore test starts a third node engine (`bnode3`, node-example-e) as the arrival node
    of mode 3, and later a Portainer CE server inside it (local-socket environment), registered
    in the central as a second instance.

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
- No operation ends with a step still running; repository passwords, node keys, the SFTP
  password, the rounds' heartbeat addresses and the second Portainer key never appear in an
  API answer (operation logs, audit log, rounds, runs, restores and alerts included) or a log,
  the master key and the one-time secrets never in a log.

Rounds, API test (`rounds.py`, stage 8), run after P4 while nodes C and D are both connected.
Each round is created for the next whole minute (UTC, every day of the week) with a success and
a failure heartbeat address; waits on the wall clock are the only fixed waits.

- P4 (scheduled part) and P11: a round of three stacks (`fw-e2e-bapp` then `fw-e2e-bsingle` on
  node C, `fw-e2e-dsingle` on node D), copies slowed as above (12 MiB each): the run starts
  within 30 s of its time and succeeds; every operation has copy kind `scheduled`, every step
  done, downtime recorded on the operation, the copy and the run item, each stack running
  again. From Docker events, each container is stopped and started once; node C's two stop-to-
  start windows do not overlap and come in the round's order, while node D's overlaps node C's
  first (the measurement can see an overlap).
- Heartbeat: the success address is called once, the failure address never; one round summary
  alert.
- Stage 9: the retention forget after the round removes the older copy of the day (the P4
  copy): it leaves the stack's list of copies and `restic snapshots` (not checked when the two
  copies fall on two UTC days).
- P10: a second round; the app and Caddy are stopped before its time and started 20 s after
  it: the run is recorded `skipped` with reason `central_off`, the `round_skipped` alert is
  open, the failure address is called once, the success address never, and no backup of the
  round's stack is started late.

Restore, API test (`restore.py`, stage 10), run last. The source is a fresh copy of
`fw-e2e-bapp` taken after its definition was read (the copy carries the Compose files). File
trees are compared entry by entry: type, mode, owner, group, modification time (busybox
`stat`, links not followed), SHA-256 of each file and the target of each link.

- P12 (mode 1, in place): files of the volume and of the bind folder edited, deleted and added,
  a mode and a link changed; after the restore both trees equal the ones at copy time, the
  safety copy (`pre_restore`) exists, the stack runs again (healthy) and the downtime is
  recorded.
- Mode 2 (new volumes, same node): the volume and the bind folder land in new volumes with the
  same trees, labelled with the copy; the stack's containers keep their start times.
- P13 without Portainer (mode 3, agent Compose route): the stack moves to node-example-e, runs
  healthy there with the same volume and bind folder trees, the old node's containers stay
  stopped, the stack belongs to the new node, a remnant claim is kept on the old one, and the
  next backup runs on the new node into the same repository. The old stack is then started again
  on the old node three times (`docker start`; `docker-compose up --force-recreate` with a restart
  policy; the same with the node's engine killed and started while it runs): each time a
  `stack.stop` succeeds, nothing runs there and every policy is "no", node-example-e keeps its
  start times, and `stack_running_on_two_nodes` is never raised.
- P13 with Portainer (mode 3, Portainer route): a second Compose project `fw-e2e-papp` (one file,
  a named volume only) on node C, backed up; Portainer CE started in node E's engine and
  registered (pinned certificate, step-up), its local environment linked to node E; the plan
  takes the Portainer route, the stack is created in Portainer on that environment, runs
  healthy with the same volume tree, and the Ferryway stack is linked to the Portainer stack.
- P17 definition canaries in the moved stacks: `fw-e2e-bapp` (agent route) and `fw-e2e-papp`
  (Portainer route) each carry an invented secret in an `environment` value; after the move the
  recreated containers on node E hold it (`docker inspect`, positive control), and it is
  scanned for in every other collector of the run (below).

Migration, API test (`migration.py`, phase 2), run after the restore, on two node engines of
its own: `mnode` (node-example-f, the old node) and `mnode2` (node-example-g, the arrival node).
Both are environments of one Portainer CE 2.45.5: the server runs in `mnode2` (local-socket
environment) and a Portainer Agent with restart policy `always` in `mnode` (agent environment),
so it is back after `mnode`'s restart. The stack `fw-e2e-mapp` is created through Portainer on
node F, so Portainer moves its own stack at the switch (route `portainer_move`): `db` (marked as a database) runs an image made
on node F with `docker commit` (never pullable) and a named volume; `web` publishes port 18080,
has a bind folder and a health check that needs the file `/run/fw-e2e-mapp/ok` of its node (a
system path, never copied: the test creates it per node); `edge` has the fixed address
192.0.2.10 on the external macvlan network `fw-e2e-mnet` (RFC 5737 subnet, parent `eth0` of the
engine; both engines' `eth0` sit on the test network's bridge, so ARP between them works). Every
container has restart policy `always`: Docker restarts such a container on a daemon restart even
when it was stopped by hand (Docker docs, "Start containers automatically", restart policies),
which is what the restart policy "no" of the switch must prevent. One migration walks all the
proofs:

- M3: a listener on port 18080 of node G's host (`nc` in the engine container): the checks
  show the red `ports.taken` row with that port, the pre-copy answers 409 `checks_failed`, and
  the stack on node F keeps its start times. The listener stopped, a new check shows
  `ports.free`.
- M1 and M6: the yellow rows accepted (among them `copy_source.database_none` and
  `images.copy` naming the local image), the pre-copy runs a cold stage 6 backup (no
  `migration.copy` child, `precopy.hot` false), creates the macvlan network and the volume on
  node G, fills them, and copies the image through the repository (`image.export`,
  `image.import`). The image is 80 MB, more than the 64 MB `/tmp` of a service container; after
  the pre-copy no row calls it "another image". Files are then written into the volume and the
  bind folder on node F.
- M4: the first switch: node G has no marker file, so `web` is unhealthy after the create, and
  the switch rolls back by itself (`rolled_back`, reason `not_healthy`): the stack is healthy on
  node F again with its policies `always`, the same Portainer stack is active on node F's
  environment, node G has no container of it, the filled volume stays on node G, the `migration_rolled_back` alert is raised.
- The second switch, after the marker is created on node G and the checks are run again: the
  stack runs healthy on node G, and the same Portainer stack is on node G's environment;
  the old containers are stopped with policy "no"; the image on node G has the id it has on
  node F; the reminder lists port 18080 and the macvlan address.
- M2: during both switches a sampler reads both engines twice a second (`docker network
  inspect` of the macvlan network): 192.0.2.10 is never on two running containers, and it was
  seen on each node; the address probe ran on node G before each create.
- M1: the volume and the bind folder on node G are identical to the stopped ones on node F
  (the same tree comparison as the restore test), the late files included; `restic snapshots`
  of the repository has no snapshot tagged `fw-copy=precopy`.
- M8: before the confirmation, node F keeps the same container ids, the volume and the bind
  folder with the trees they had at the stop, the macvlan network and the Portainer stack, and no
  `stack.remove` was sent there
  (checked again after M5 and M7).
- M5: node F's engine restarted (`docker restart`: daemon and agent): once its agent is
  connected again and for 20 seconds more, the old containers stay stopped with policy "no" and
  Docker records no start of them, while a control container with policy `always`, stopped by
  hand before, is started by the daemon.
- While the migration waits, two old containers are started by hand on node F: they are stopped
  again with policy "no", the alert `stack_running_on_left_node` opens, the stack on node G keeps
  its start times and `stack_running_on_two_nodes` is not raised.
- M7: a round created before the migration (disabled) is enabled for the next minute: it
  succeeds, its backup runs on node G into the same repository, and every copy listed before
  is still listed. After the confirmation, once the forget it starts has removed the copies that
  served only the migration, the round's copy and the pinned final copy (made on node F) are
  listed and `restic snapshots` has them, and the round still holds the stack, on node G.
- Confirmation (typed name, step-up): the migration closes; `stack.remove` reached node F only
  after `confirmed_at`; the old containers and the volume are gone, the Portainer stack stays (it
  moved), the bind folder is kept with the same tree (it is never removed) and listed as kept, and the stack
  still runs on node G.

Then the stack `fw-e2e-aapp`, which Portainer cannot express (`env_file`), goes the agent's
Compose route. It has no database, a service that runs once and ends, a volume to which a line a
second is appended, a bind folder and an external network whose label holds a canary:

- the network on node G has the label, and no answer about the migration and its operations holds
  its value, in clear or as base64;
- an empty volume of the same name on node G is used, also after the pre-copy has filled it;
- a volume added after the pre-copy is copied by the next one;
- a migration cancelled after its pre-copy, then "Try again": volumes and folder filled before
  give yellow rows and the pre-copy succeeds;
- "Back to the old node" after the switch, with files written and deleted on node G: both nodes
  have the same files, and node F has every line that node G had written;
- "Remove what was left" on node G, a new migration, the confirmation: the service that has ended
  does not prevent it;
- a last migration from node G to node F, which is revoked before the confirmation: the return
  with `arrival_lost`, refused before (`arrival_not_lost`), starts the stack on node G with its
  data as at the switch, and a backup of it succeeds. Node F stays revoked.

Routes between Docker and Portainer nodes, and the pause of Portainer's Git updates (`routes.py`,
part of the migration): the head of the file says what each scenario proves (R1 to R6 of
`docs/dev/phase2-portainer-design.md`, 1.8). It adds node H (`mnode3`, node-example-h, Docker only) and
uses node C. What makes the proofs worth something:

- the Git server (`gitserver.py`, in the runner) asks for a login, and the stack's image comes from
  a registry in each engine: Portainer's Git redeploy always pulls, and with an image it cannot
  pull "nothing started" would be true for the wrong reason;
- the controls come first: the webhook, and the polling alone, start a stack stopped by hand;
- where nothing may start, a push, a webhook call and 75 seconds (the polling's interval is one
  minute) pass on a stopped stack; the final copy is slowed down to make room for them;
- the Docker events of both engines are followed from beginning to end (`RunWatch`): a stack never has
  containers running on two nodes, not even between two looks;
- the webhook id, the Git password and a value of the stack are among the secrets that no answer,
  alert or log may hold.

Recovery, API test (`recovery.py`, stage 11), run after the migration. `./dev e2e` builds the
offline tool `ferryway-recover` from `tools/recover` (static, `.cache/e2e-bin`) for it. The source
is a fresh copy of `fw-e2e-bapp` on the node that holds it, then a catalog copy on every
destination ("copy now") and a first comparison.

- P16, with app and Caddy stopped, the procedure of the user manual's recovery page ("Without
  Ferryway"): the tool (master key on standard input) gives the catalog password; plain restic
  0.20.0 dumps the newest catalog from the local destination; its `stacks` and `repositories`
  tables name the stack's repository (also among the repository folders) and its
  `backup_copies` table the copy (complete, with data, kind `scheduled` or `manual`; never
  restic's `latest`, which a node writing to its own repository can make point elsewhere); the
  tool gives the repository password (a bad key is refused, nothing printed; another
  installation's key gives a password and restic answers "wrong password or no key found"); the
  data snapshot is listed, its manifest read from the copy's metadata snapshot (the one with the
  same `fw-op` tag) names the stack and the volume; the volume is restored by snapshot id
  (`"$SNAP:/data/volumes/<volume>"`) into a scratch folder and straight into a new Docker volume
  with the restic image: both the same tree as at copy time.
- P15: the SQLite file with its `-wal`/`-shm` and the master key file deleted from the data
  volume, the central started: setup mode with a new setup code; "restore an existing
  installation" through the API with the typed key (a wrong master key refused with
  `master_key_wrong`), key file written again, same CA, comparison without difference; the same
  user signs in with the same password and TOTP; both alert channels deliver their tests again;
  every node connected before reconnects on its own (agent containers not restarted, no new
  enrolment); a revoked node (a full run has node D) is still revoked and its certificate is
  refused on the agent channel (close code 4403, "revoked"). When the build has the recovery
  hold, "back up now" and "copy now" are refused with `recovery_hold`, its alert is open and
  delivered to both channels, and the administrator's confirmation (step-up code) releases it.
  Then a backup to the local and one to the SFTP destination succeed; a second comparison is
  still clean.
- P17: the Compose fixture carries an invented secret in an `environment` value and an invented
  note as a command argument (masking leaves it visible). The secret is in the clear view of the
  definition and the note in the masked views (positive controls); nowhere else: masked views
  (the secret), other API answers (the note), audit exports (CSV, JSON), the catalog, the
  database files of the data volume (read as soon as the central stops, and again once
  rebuilt), `restic snapshots --json` of every repository; nor are the derived passwords, node
  keys, the SFTP password, the Portainer key or the master key. `check_leaks` then scans every
  API answer and log of the run, and every alert delivered (`alertsink.py`): before the rounds a
  webhook channel (JSON body, invented header value and HMAC secret) and a Telegram channel (its
  Bot API address set to the same listener in the runner, invented bot token) take every event;
  both channel tests must arrive, again after the restore, on a full run at least one real alert
  per channel too, and no delivered body or header holds a planted secret or either definition
  value.

Leak sweep, API test (`sweep.py`, S11), after the recovery and before `check_leaks`:

- service containers: a thread polls every node engine of the backup part for containers
  labelled `io.ferryway.component=service` while they live and keeps each one's `docker
  inspect`; an error of the thread fails the run, and a full run must have seen at least one
  of a backup and one of a restore;
- agents: `docker inspect` of every agent container of the backup part (each node must give
  one); each holds its own enrolment token (the pasted command; positive control) and no other secret;
- agent state: every file of each agent's state volume (each node must give some) except the
  identity files (`*.pem`):
  the journal (kept for days after an operation: at least one entry and one log spool,
  `journal/<id>.log`, must be there) and the restore stores;
- `restic snapshots --json` of the repositories on the SFTP destination (the local
  destination's are read by `recovery.py`);
- the crawl: every GET route of `/openapi.json` as the administrator and as an observer created
  for it, path parameters from ids seen in earlier answers; no 5xx, and on a full run no route
  left unreached. The crawl's answers may hold none of the secrets below, the master key and the
  ones shown once at setup and enrolment included; the answers of the rest of the run, which show
  those once by design, are scanned by `check_leaks` for all the others.

Each is scanned for every planted and derived secret of the run (the canaries, the node keys,
the repository passwords, the alert channel secrets, the SFTP password, the Portainer keys,
the master key, the setup password and the enrolment tokens), as it is, JSON-escaped,
URL-encoded, in hex and in base64 at the three byte offsets (`central/tests/leak_forms.py`, the
forms of the central's secrets suite; the reversal of rclone's obscuring is only in that suite).
The checks of the sweep are tested without containers in `central/tests/test_e2e_sweep.py`.

Browser test, P17: the setup wizard (password, setup code, TOTP secret, recovery codes, master
key), the sign-in, the "Add node" dialog (enrolment token), the clear view of a definition and
the Portainer instance form (API key) are each checked while they show their secret (positive
control) and again once left: the rendered DOM with the live values of the form fields,
`localStorage`, `sessionStorage` and every IndexedDB store hold none of them; again at the end
of the test.

Browser test, stage 8 and 10 pages: a disabled round made in the round editor (time, every day,
the Compose fixture) appears in the list in English and Italian; the Restore and Activity pages
open without browser errors or 5xx answers.

Browser test, P18 (`web/e2e/walk.ts`): a local destination is added, the round is run now (an
operation, a copy, a round run, its alert) and a restore plan is made from the copy (never
started, discarded at the end), then every route of the router (lists, details of a stack,
operation, alert, round, round run and restore, the restore wizard, a missing page) is opened in
English and again in Italian. Each screen fails on `<html lang>` not matching, on a text shaped
like a message key (a top-level namespace of the catalog then dotted names: a missing message,
even one whose key is built at run time), and in Italian on any text node or label attribute
(`placeholder`, `title`, `aria-label`, `alt`) equal to an English message whose Italian differs
(code, the lines of an operation's log and the audit table's action codes excepted). The screens before sign-in (every setup wizard
step, the "restore an existing installation" form, both sign-in steps) are checked the same way
in Italian and English through the page's language switcher, without reloading the wizard.

The walk also opens the migration pages: the list, the arrival node page (no other node here) and
`/migrations/{id}` in every state of `web/e2e/migration-mock.ts` (checks with red and yellow rows,
pre-copy, ready to switch, switching, rolled back, rollback failed, waiting for the confirmation,
returned, closed...). Only the answer of that one route is invented: a real migration needs a
second node, and `./dev e2e` makes it (`migration.py`).

The same examples give the migration screenshots, without a central (not part of `./dev e2e-ui`):
every state and the whole way from the stack page to the confirmation and to the return, on a
desktop and a phone, in both languages. Each screen is also checked for missing texts, browser
errors and a page wider than the window.

```sh
./dev web-build
docker run --rm -u "$(id -u):$(id -g)" -e HOME=/tmp -e FW_SHOTS_DIR=/shots \
  -v <output directory>:/shots -v "$PWD:/src" -w /src/web \
  mcr.microsoft.com/playwright:v1.65.2-noble \
  npx playwright test --config e2e/migration-shots.config.ts
```

`e2e/portainer-backup-shots.config.ts`, run the same way, shows the backup of Portainer's
configuration in Settings and its guided restore.
