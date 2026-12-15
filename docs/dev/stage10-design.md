# Stage 10 design – restore (agent part and central contract)

Contract for stage 10, agent side. Behaviour source: specification sections "Ripristino",
"Definizioni degli stack", "Agente" (operazioni fisse, container di servizio), "Migrazione" (phase C,
single node guarantee, network rules), "Percorso dei dati e cifratura" (read-only permission for a
restore). Owner decisions used: a copy is restored into a volume, also on another node (1 Dec);
definitions from Portainer, else the one read from Docker and saved with the copy (1 Dec); on nodes
without Portainer Ferryway recreates the stack itself (10 Dec); a node reaches a repository only
with an operation in progress assigned to it, read-only for a restore (10 Dec); a stack restored in
full on another node stays the same stack: it changes node and keeps repository, rounds and history
(10 Dec); if the origin node is reachable and the stack runs, Ferryway stops it and sets its restart
policy to "no" before the restore (10 Dec); Compose in the agent as a program in the image (10 Dec).
Evidence: `spikes/stage0/REPORT.md` (C3, C6, C7, C8, E1, E4), `spikes/stage4/REPORT.md` (K1, K4,
K6, K8, K12, K13), `spikes/stage6/REPORT.md` (B1–B3) and the stage 10 checks R1, R2 below
(scripts in `spikes/stage10/`). The stage 6 design (backup) defines the copy model this stage reads.

In (this track): the agent operations, their protocol messages, the in-container helper, unit tests
with fakes, an integration test against a real Engine, and the central contract below.
Out (other tracks or later): the central orchestration code, the API and the web pages, the stage 6
journal, stop/start/health machinery and long-operation slot (this track hooks into the dispatcher
with one line and keeps its own slot until they are merged), image export/import (migration),
Portainer stack creation (central, Portainer API), file browsing (specification: out of version 1).

## Resolved

Technical points settled here (none changes an owner decision).

1. **Six operations, no stop or start inside them.** `restore.volume.create`,
   `restore.network.create`, `restore.data`, `restore.images.check`, `restore.stack.recreate`,
   `restore.restart_policy`. `restore.data` never stops anything: it refuses when a running
   container uses a target (specification rule). Stopping and starting a stack is the stage 6
   machinery (journal, order, guaranteed restart, health rule); the central sequences the steps.
2. **Definition from the copy.** Every operation that needs the definition (`images.check`,
   `stack.recreate`) reads it from the copy's metadata snapshot with `restic dump` in a service
   container; the central sends only the repository access, snapshot ids and enums. Image
   references, file paths, working directory and project name never come from the central
   (specification: no free paths, commands or images chosen by the central). Volume and network
   creation take name, driver, options and labels from the central, as the specification's
   operation table says, with the checks below.
3. **Metadata snapshot layout (contract with the backup stage).** The central writes the stage 4
   definition bundle (format 1, canonical JSON: `compose`, `portainer`, `docker`) of the version
   linked to the copy at `/ferryway/definition/bundle.json` in the metadata snapshot (stage 6:
   `paths=["/ferryway"]`, tag `fw-kind=meta`). The agent reads only that file (limit 8 MiB).
4. **Data snapshot paths** (stage 6 design): volumes at `/data/volumes/<volume name>`, binds at
   `/data/binds<absolute host path>`. A restore item names its source in the copy; the agent
   restores `<snapshot>:<that path>`. A source missing from the snapshot fails with
   `source_missing` before anything is written.
5. **Bind folders are restored to their original host path** (owner question 1 below): only paths
   present in the copy, absolute and clean, no `:` or `,`, not protected (rule 19), not used by a
   running container or a container outside the stack, empty or explicitly confirmed. A single-file bind is refused (`unsupported_path`): restic's subfolder
   restore needs a directory, and restoring the parent would overwrite the parent's metadata.
6. **Read-only repository.** Every restic call runs with `--no-lock --no-cache` (E4: a restore with
   only GET/HEAD works with `--no-lock`; the data grant of a restore is `read`).
7. **Root of the target.** restic leaves the `--target` directory's own owner, mode and times as
   they were (R1). The helper reads the directory's node with `restic ls --json` first and applies
   them after a successful restore, so a database volume gets back its 0700 owner-only root.
8. **Capabilities of the restore container:** `CHOWN DAC_OVERRIDE FOWNER FSETID MKNOD` (R1: without
   `FSETID` a setgid bit is lost; without `DAC_OVERRIDE` a second restore over existing files
   fails). The probe and Compose containers get `DAC_READ_SEARCH` only (K12); the file writer gets
   `DAC_OVERRIDE` only.
9. **Non-empty targets.** A probe container (read-only mounts, no network, no secret) checks every
   target before anything is written; non-empty targets fail `target_not_empty` unless
   `overwrite_nonempty` is set (specification: explicit confirmation). The restore container checks
   again. In-place restores set the flag after the typed confirmation of the stack name.
10. **Long operations.** Run on a context detached from the connection (a dropped channel does not
    stop a restore half-way), one at a time (`BUSY` otherwise), bounded by `timeout_s` (data: default
    and maximum 24 h; images 30 min, max 6 h; recreate 60 min, max 6 h; volume, network and policy
    2 min). `deadline_unix_ms` is the delivery deadline only (as in stage 6). Cancel sends SIGINT to
    the service container (the helper interrupts restic), then SIGKILL after 15 s; a read-only
    restore holds no lock, so nothing is left in the repository. A step's own limit inside an
    operation (probe and file writing 2 min, definition dump 10 min) ends as `helper: timeout`,
    not as a Docker error. Checked on a real Engine with the repository server paused: cancel and
    timeout end through SIGINT within seconds, no service container left (integration test).
11. **Results after a lost connection.** Every result is kept in memory (24 h, at most 50) and
    reported in every `Resync` as a `JournalEntry` with the whole `OperationResult` in
    `restore_result` (field 300): there is no result acknowledgement, so a frame sent just before
    the connection dropped may be lost; the central ignores a late duplicate (stage 6 rule "a
    late result is recorded, the state does not change"). A running restore is reported as
    `running`, and in the heartbeat's `current_operation_id`. A result produced after a
    reconnection is sent on the new connection, and so are its `Progress` frames. Kept in memory
    only until the stage 6 journal is merged (integrator note 2).
12. **Compose recreate.** Files are written back to their original paths by a service container
    with legacy binds of the working directory and of each file's directory outside it (a legacy
    bind creates a missing directory, K4). Identical files are left alone; a different one stops
    the operation (`files_differ`, paths listed, nothing written) unless `confirm_overwrite_files`;
    a non-regular file, or a symlink in a directory below the mounted root, is refused. New compose
    files get 0644, `.env` and env files 0600 (they carry values), owner root; an overwritten file
    keeps its owner and mode. Then the pinned Compose (5.8.0) runs in a container with the socket
    and the directories read-only: `-p <project> --project-directory <dir> -f <file>...
    [--env-file <file>] up -d --no-build` (C8, K13, R2). Its output is discarded: Compose errors
    can quote file lines and values; only the exit code is reported. "Definition moved" copies
    (`missing_files` not empty) refuse this source: the central uses the Docker description.
13. **Description recreate.** For a single container, or a project whose files are not usable:
    every container is created with its described `Config` (image by `Config.Image`, never the
    origin image ID, K8), `HostConfig` and per-network `IPAMConfig`/`Aliases`/`DriverOpts`, in
    dependency order (Compose `depends_on` labels, `container:` network/pid/ipc modes,
    `VolumesFrom`; K6), then the non one-off containers are started in that order, each after its
    dependencies are running (healthy for `service_healthy`). Networks and named volumes must exist
    (`network_missing`, `volume_missing`). Compose labels are kept, so Compose sees the containers
    as its project. A container in another container's network namespace shows that container's
    hostname in its inspect document and the Engine refuses it at create ("conflicting options:
    hostname and the network mode", integration test): hostname, domain name, exposed and
    published ports, links, DNS and extra hosts are cleared for `container:` network modes (they
    belong to the namespace owner). On a create or start failure the containers this run created
    are removed (a retry would stop at `stack_exists`); containers that started but are not healthy
    stay, for diagnosis. The Compose route cannot tell what a failed `up` created: those
    containers stay and the central offers to remove the project.
14. **Health after recreate.** Up = running, not restarting, healthy when it has a healthcheck;
    or exited with code 0 as a run-once container (a service another waits for with
    `service_completed_successfully`, or one whose restart policy is "no" or on-failure, which
    restart only on a non-zero exit or never:
    https://docs.docker.com/engine/containers/start-containers-automatically/); the exit code is
    reported. Polled every second until the health timeout
    (default 300 s, specification), which also bounds each dependency wait of the description
    route: `service_started` (running or exited 0), `service_healthy`, and
    `service_completed_successfully` (exit 0; another code fails `not_healthy` at once). A
    dependency that does not get there leaves the containers already started, states reported. This is a subset of
    the stage 6 rule (no 10 s stability window); the integrator may swap in the stage 6 function.
15. **Existing names.** Volume: same driver and options → `existed` (labels reported, not
    changed); other settings → `conflict`. Network: driver, internal, IPv6, the options given and
    the IPAM pools given compared (a gateway the engine chose is not a difference, K8) →
    `existed` or `conflict` with the setting names (attachable and the IPAM driver included);
    labels are reported (`labels_differ`), not a conflict, as for volumes: a network made by hand
    without Compose's labels is `existed` + `labels_differ`, and the central decides (whether
    Compose then adopts it is not tested here). Recreate: any container of the project or with
    a described name → `stack_exists` (migration check "Nomi").
16. **Checks on creation parameters.** Volume: Docker name rule, no 64-hex (anonymous) names,
    local options limited to `type`, `o`, `device`, types `none` (bind-backed, `o=bind`, device
    absolute, not a system path), `nfs`, `nfs4`, `cifs`, `tmpfs`; options are secret (K4) and never
    echoed. Network: drivers `bridge`, `macvlan`, `ipvlan`; predefined names refused; subnets,
    gateways and ranges parsed; `parent` an interface name; no gateway invented (K8).
17. **Images.** `images.check` (and the recreate preflight) list the images of the description:
    present on the node → `present`; else `pull=true` pulls (`pulled`), `pull=false` asks the
    registry (`DistributionInspect`, `pullable`); else `unavailable` with `not_found`,
    `unauthorized`, `unreachable` or `error`. The Engine API carries no registry credentials, so an
    image of a private registry, like a locally built one, must already be on the node (or be
    imported by the migration's image operations). A present image whose local ID is not the one
    the copy recorded is flagged `differs_from_copy` (informational only: an updated tag or
    another architecture gives another ID; whether another image store does is not checked here).
    Same node, same image: not flagged (integration test). Engine errors of a container create
    or start are logged as a class only (`not_found`, `conflict`, ...): their text can echo the
    configuration.
18. **Restart policy.** `SET_NO` sets "no" on every container of the stack and returns the previous
    policies; `RESTORE` puts back the given ones (the central keeps them). Before changing any,
    `SET_NO` journals the previous policies by container ID in the agent's state directory
    (`restore-policies/`, mode 0600, atomic write; records older than 30 days ignored): a repeated
    `SET_NO` (result lost, agent restarted) returns the journaled policy of a container it already
    set to "no"; a `RESTORE` drops the record; a journal that cannot be written fails `state`
    before anything changes. A stack with
    no container (Portainer's stop removes them, C5) is not an error; missing containers are listed.
    The result lists the containers running at the end.
19. **Protected host paths.** A restore runs `--delete`, so any host path it writes (bind folder,
    device of a bind-backed volume, Compose working directory and file folders), and any path bound
    read-write into a recreated container (point 24), must not be: on the stage 4 system list
    (`/proc`, `/sys`, `/dev`, `/run`, the Docker and containerd data, a few `/etc` files, `/`); a
    standard top-level directory itself (`/bin /boot /etc /home /lib* /media /mnt /opt /root /sbin
    /snap /srv /tmp /usr /var`); any parent of the Docker or containerd data (`/var/lib`); in a
    denied tree: the operating system (`/usr /boot /bin /sbin /lib* /snap`), package databases
    (`/var/lib/dpkg`, `apt`, `rpm`, `dnf`, `yum`, `pacman`, `apk`, `snapd`, `flatpak`, `systemd`),
    and the `/etc` folders whose content runs as root or decides who is root (cron, init and rc,
    systemd, sudoers.d, pam.d, security, ssh, ssl and pki, profile.d, network hooks, apt and other
    package managers, kernel and module settings, docker, containerd, ...); below `/var`, anything
    but `/var/lib/<app>`, `/var/opt/<app>` and `/var/www/<site>`; a home directory itself (`/root`,
    `/home/<user>`), its hidden entries and its `bin` folder (on the login PATH). Allowed:
    `/etc/<app>`, `/srv/<app>`, `/opt/<app>`, `/mnt/<disk>`, `/media/<disk>`, `/tmp/<dir>`,
    `/home/<user>/<folder>` (Compose projects often live there) and non-standard top-level
    directories (`/data`, `/volume1`). Refused with `system_path`. The `/etc` list is a deny list
    (best effort); paths are checked again on their real path (point 25). containerd's data
    directory and everything below it stay protected here although a backup may copy a bind on
    them (owner decision of 11 Dec, which is about the backup): a restore writes with `--delete`,
    and the image content and snapshots there serve every other container (writing a layer
    changes every container that uses it). A bind on that directory or below it is restored into
    a new volume (mode 2); in place, and a recreated container that binds it read-write, are
    refused (owner question). Both refusals show before anything is stopped: a bind written by
    the restore fails the `restore.data.check` run (`system_path`, red `targets` check), a
    read-write bind of a recreated container fails the `restore.stack.check` run
    (`unsafe_setting`, red `recreate` check). A read-only bind below it is allowed on recreate; the directory
    itself and its parents stay refused read-only too.
20. **Network of the service containers.** Those that reach the repository join the agent
    container's network mode and networks; the probe, file writer and Compose containers have no
    network (Compose talks to the Engine through the socket; the Engine pulls).
21. **Leftover service containers.** At start, before the channel opens, the agent removes every
    container labelled `io.ferryway.component=service`, `io.ferryway.restore=true` and
    `io.ferryway.operation=<id>`: after an agent crash restic must not keep writing into a volume
    nobody follows. The backup's service containers carry the same operation label but not the
    restore one, and stage 6 sweeps them itself. The operation stays `unknown` on the central until
    an administrator closes it (no journal yet, integrator note 2).
22. **Pulled images are inspected again** before being reported `pulled` (a pull stream can end
    without the image).
23. **Targets belong to the stack.** With `stack_key` set, a volume target must be the copy's own
    name (`target == source`), a volume labelled with the stack's Compose project, or a volume a
    container of the stack mounts; else `target_outside_stack` (specification: names come from the
    stack's inventory). A Compose stack with no container left (Portainer's stop removes them, C5)
    is accepted: its volumes keep the project label; a `container:` key with no container stays
    `stack_unknown`. Without a stack, a non-empty target may be overwritten (with the
    confirmation) only when it has the copy's own name: a new volume (mode 2, 3) is empty, and an
    unused volume of another stack is never written over. Bind folders are restored to the path
    of the copy, so they are tied by construction.
24. **Host-access rule of a recreate.** The definition comes from the copy's metadata snapshot,
    which the central writes (stage 6 copy model), so it does not limit a compromised central.
    Neither route creates what amounts to root on the node (specification: no shell on nodes, no
    images or commands chosen by the central): privileged mode, capabilities outside the Engine's
    default set (Docker documentation, "Runtime privilege and Linux capabilities"), devices and
    device cgroup rules, the host's PID, IPC or user namespace, `seccomp`/`apparmor` unconfined
    or any custom profile (only the Engine's `builtin` seccomp and `docker-default` AppArmor
    profiles are kept: an inline seccomp profile may allow every syscall), `label=disable`,
    `systempaths=unconfined`, the PID or IPC namespace or the volumes (`volumes_from`) of a
    container outside the recreated stack (the agent's own container would hand out its Docker
    socket, or `/proc/<pid>/root`; Compose `service:` references to the project's own services
    are allowed, `container:` ones are not), the Docker or containerd socket (any mode, also the
    agent's own socket path, also as the `file` of a Compose secret or config, which Compose
    bind-mounts read-only and a read-only socket still accepts `connect()`), read-write binds of protected paths (point 19), read-only binds of
    the system list or of a parent of the Docker data (`/proc` gives `/proc/<pid>/root`), and
    bind-backed volumes (existing, created by Compose from `driver_opts`, or by a volume mount's
    driver options) on protected paths. Refused with `unsafe_setting` and the list in
    `unsafe_settings` (`<container or service>: <setting>`, names and paths only); nothing is
    created. The description route reads `HostConfig`; the Compose route runs `config --format
    json` (Compose 5.8.0 output shape checked on this host) in a service container with the files
    read-only and no socket, after the files are written and before `up`. Masked and read-only
    `/proc` paths are left to the Engine's defaults (an empty list in the copy would unmask them).
    Not covered: the image and command themselves (an unprivileged container of the central's
    choosing); only a definition written or signed by the agent in its own data snapshot closes
    that (backup track; integrator note 10). Owner question 4.
25. **Real host paths (symlinks).** Docker and mount(2) follow symlinks in a bind source and in the
    device of a bind-backed volume (checked on Engine 29.10 with `wa10-*` objects: the container saw
    the link's target; `MountPoint.Source` shows the link path for a bind and
    `/var/lib/docker/volumes/<v>/_data` for a bind-backed volume; a `Mounts`-type bind of a missing
    path fails and creates nothing). A probe container mounts the host's `/` read-only at `/host`
    (no network, no secret, `DAC_READ_SEARCH`) and resolves each path one component at a time with
    `Lstat`/`Readlink` (absolute targets read from the host's root, at most 40 links): real path,
    symlink crossed, exists, directory, empty. A restore target or Compose root with a symlink, a
    file in the middle or that is not a directory is refused (`unsupported_path`); the in-use rule
    compares targets with the real paths of every container's bind sources and bind-backed volume
    devices (point 26); the host-access rule checks binds and devices on their real paths too. The
    probe creates nothing: a missing bind folder counts as empty.
26. **In-use rule across kinds.** A target's host directory (bind folder, or device of a
    bind-backed volume, read from the volume's options, `o=bind` with any `type`) is compared both
    ways with every container's bind sources and the devices of the bind-backed volumes they mount,
    lexically before the probe and on real paths after it; volumes are also matched by name.
27. **Sources before writing.** After the probe and before any restore, one service container runs
    `restic ls <snapshot> <source>` (not recursive: the directory and its entries) for every item:
    `source_missing` or `unsupported_path` (not a directory) before anything is written, since the
    restore container's legacy bind creates a missing bind folder.
28. **Agent stopping.** On SIGTERM the agent cancels the running restore before closing the
    channel: no new operation is admitted, the service container gets SIGINT, 3 s of grace
    (`docker stop` waits 10 s by default before SIGKILL:
    https://docs.docker.com/reference/cli/docker/container/stop/), then is removed; the agent waits up to 7 s for the
    result (`cancelled`, detail `cancelled: agent_stopping`) to be sent and kept, then closes the
    channel. A restore never goes on writing after the agent is gone; the log line is the local
    record until the journal (integrator note 2).
29. **Host directories get no device nodes and no setuid files** (fixer, 11 Dec). A copy is
    written by a node; restoring it into a host directory (bind folder, device of a bind-backed
    volume) with `CHOWN`, `FOWNER`, `FSETID` would put its device nodes and setuid/setgid root
    files on the host of another node. Before anything is written, the `sources` step lists
    such a source recursively (`restic ls --recursive`) and refuses it (`unsupported_path`,
    detail `<source> device_node` or `<source> setuid_file`, never a name from the snapshot)
    when it holds a block or character device or a regular file with the setuid or setgid bit;
    setgid directories pass (group inheritance). Its restore container gets no `MKNOD`. Named
    volume targets keep the full set (the files stay inside containers). Owner question 5.

## Operations (agent)

All parameters are typed (`proto/ferryway/agent/v1/channel.proto`, messages `Restore*`, oneof
fields 300–305 in `Operation.typed_params` and `OperationResult.typed_result`). Each result carries
`RestoreFailure failure` (also on failure; `detail` = the code plus object names, never secrets,
file content or Compose output).

| Type | Parameters | Does | Main failures |
| --- | --- | --- | --- |
| `restore.volume.create` | name, driver, driver_opts, labels | create, or accept an identical one | conflict |
| `restore.network.create` | name, driver, options, labels, internal, attachable, enable_ipv6, ipam | same for a network | conflict |
| `restore.data` | repository, data snapshot id, stack_key or "", items (volume source→target, bind path), overwrite_nonempty, timeout | check all, probe all, then per item: `restic ls` root, `restore --delete`, root fix | volume_missing, volume_not_local, in_use, used_outside_stack, target_not_empty, source_missing, repository, restic |
| `restore.images.check` | repository, meta snapshot id, pull | dump the bundle, check images | definition_missing, image_unavailable |
| `restore.stack.recreate` | repository, meta snapshot id, source (compose files / description), confirm_overwrite_files, pull, health timeout | dump the bundle, check names and images, write files + Compose up, or create + start from the description, wait healthy | stack_exists, image_unavailable, files_differ, compose, network_missing, volume_missing, start, not_healthy |
| `restore.restart_policy` | stack_key, SET_NO or RESTORE (+ policies) | journal the previous policies (SET_NO), update restart policies | docker, state |

Repository access: `rest:https://<agent endpoint>/repo/<destination uuid>/<repository uuid>/`
(stage 5 route; no user-info, query or fragment) and the repository password. The password, the
node's client certificate with its key and the central CA reach the service container only on its
stdin; the helper writes the PEM files to the container's tmpfs (0600) and gives the password to
restic in its environment (E1). They never appear in the container description, logs, results or
the journal.

### Service containers

From the agent's own image (`HelperImage` overrides it for tests), entrypoint
`ferryway-agent restore-helper`, profile of `svc` (read-only root, `CapDrop ALL` plus the listed
capabilities, `no-new-privileges`, no log driver, tmpfs `/tmp` 64 MiB, removed afterwards),
labels `io.ferryway.component=service` and `io.ferryway.operation=<id>`, name
`ferryway-svc-r<op>-<random>`.

| Action | Mounts | Network | Capabilities | Secrets |
| --- | --- | --- | --- | --- |
| probe | host `/` read-only at `/host`, volume targets read-only at `/probe/<i>` | none | DAC_READ_SEARCH | none |
| sources | none | agent's | none | repository |
| restore | target volume (or legacy bind) at `/restore/target` | agent's | CHOWN DAC_OVERRIDE FOWNER FSETID MKNOD | repository |
| dump | none | agent's | none | repository |
| write-files | legacy binds of the roots at the same path | none | DAC_OVERRIDE | none (definition content) |
| compose-config | roots read-only | none | DAC_READ_SEARCH | none (definition content; only names and paths leave) |
| compose-up | socket (host source of the agent's own socket mount), roots read-only | none | DAC_READ_SEARCH | none |

Helper protocol: one JSON request on stdin; JSON lines on stdout: restic's `status`, `error` and
`summary` lines (forwarded for progress), then one `{"message_type":"ferryway_result", ...}` line
with an error code (`source_missing`, `target_not_empty`, `repository`, `restic`, `files_differ`,
`compose_failed`, ...), restic's exit code, the summary, the probe answers, the dumped content or the
file lists. restic's own `exit_error` messages are logged by the agent locally, never sent.

### Order of the checks in `restore.data`

1. Live state: the stack (when given) must be in the inventory (a Compose stack with no container
   is accepted, point 23); every container of the node is inspected, Ferryway's included.
2. Per item: volume exists, is local or bind-backed (NFS, CIFS, plugin volumes are recreated only,
   stage 4); bind path and bind-backed device pass the path rules; volume target tied to the stack
   (point 23); users of the target (volume by name; host directory by overlap with bind sources and
   bind-backed devices, point 26) — any running one → `in_use`; any non-Ferryway one outside the
   stack → `used_outside_stack`.
3. Probe (point 25): host paths resolved, symlinks refused, the in-use rule again on real paths,
   emptiness; non-empty without confirmation → `target_not_empty`; non-empty, confirmed, without a
   stack and with another name than the copy's → `target_outside_stack`. Nothing written.
4. Sources (point 27): every source is a directory of the snapshot.
5. Restore item by item; the first failure stops the operation (items already done are reported
   `done`). An item gets `write_started` just before restic runs for it: a restic stopped
   mid-write (cancel, timeout) reports no counts, and the central's partial-write alert needs to
   tell such an item from one never reached. Progress: one `Progress` frame per item start and at most one every 2 s from restic's
   status (`percent_done`).

A container that starts while the restore runs is not prevented (the Engine has no volume lock); the
central holds the node lock and the stack is stopped, so only a manual start can do it.

## Central contract (orchestration, other track)

The node lock (one long operation per node) and the repository lock (shared with backups) of stage 6
apply to every step. The data grant for each step that reads the repository is `read`
(GET/HEAD only), created when the operation is sent, ended with its result (stage 5). Each step is
one operation; the central sends the next one only after the previous result.

### Mode 1 – in place (same node, same volumes)

1. Confirmation: typed stack name and step-up (specification).
2. Safety copy: a stage 6 backup of the stack, kind `pre_restore`, unless the user skipped it
   explicitly.
3. Stop: the stage 6 stop machinery (journal, reverse order; see integrator note 0). Recommended:
   `restore.restart_policy` `SET_NO` first, so a node reboot during the restore does not start
   containers on half-written data; the previous policies are kept by the central.
4. `restore.data` with `stack_key` = the stack, items = all or the chosen volumes (and binds),
   `overwrite_nonempty=true` (confirmed in step 1). When a Compose stack was stopped through
   Portainer its containers are gone (C5): the same `compose:<project>` key is accepted (its
   volumes keep the project label, point 23).
5. `restore.restart_policy` `RESTORE` with the saved policies, then the stage 6 start and health
   check. Steps 3–5 follow the guaranteed-restart rule: whatever step 4 returns, step 5 runs.
6. Audit and operation record: outcome and duration.

### Mode 2 – into new volumes (same or another node; the stack is not touched)

1. `restore.volume.create` for each target with a new name (UI default `<volume>-restore-<date>`,
   editable), driver and options of the original, **without** Compose labels (the volumes are not a
   project's).
2. `restore.data` with `stack_key=""` (no container may use them), `overwrite_nonempty=false`.

### Mode 3 – full stack on another node

1. Origin node reachable and stack running (owner decision of 10 Dec): `restore.restart_policy`
   `SET_NO` on the origin, then the stage 6 stop (or Portainer's stop for a Portainer stack). The
   previous policies are kept for the "back to the old node" command. Origin unreachable: the UI
   warns that the stack must not be started there again (the central refuses to start a stack on a
   node that is not its current node, specification).
2. Arrival node checks (fast reads and these operations): inventory (names: no stack, container or
   non-empty volume with the same name), `restore.images.check` with `pull=true` (images ready
   before the downtime grows).
3. `restore.network.create` for each external network of the definition (name, driver, options,
   IPAM, labels, as read on the origin); for the description route also the project networks, with
   their Compose labels (R2: Compose adopts them).
4. `restore.volume.create` for each volume with its name, driver, options and Compose labels (C6,
   R2); `restore.data` with `stack_key=""` for all volumes and bind folders of the copy.
5. Recreate:
   - arrival node in Portainer: the central creates the stack with the Portainer API and the
     definition saved with the copy (specification; not an agent operation);
   - arrival node without Portainer: `restore.stack.recreate`, source `compose_files` when the
     copy's definition source is `compose_files` and its files are complete, else
     `docker_description`; `confirm_overwrite_files` only after the user confirmed the listed
     paths. A Portainer-made stack goes through `docker_description` (owner question 2).
6. Identity: the same `Stack` row moves to the arrival node (`node_id` changes; repository, rounds,
   history and copies stay); the stack key on the new node is the one the recreate result returns.
   The origin's containers stay stopped with restart policy "no" until the user confirms their
   removal (migration phase D rule).
7. Failure before step 6: the central removes what it created on the arrival node only if the user
   asks (volumes stay, for a faster retry, as in the migration rollback), and offers to restart the
   origin (`restore.restart_policy` `RESTORE` + stage 6 start).

## Integration test (light, real Engine)

`agent/internal/restore/integration_test.go` (build tag `integration`), run by `./dev
go-it-restore` (new command; `FW_IT_COMPOSE=<host Compose 5.8.0 binary>` adds the Compose route):
the test binary runs in an `alpine:3.22` container labelled as the agent, with the Docker socket,
on a private network; it starts `rclone serve restic` (`rclone/rclone:1.76.1`) over TLS with client
certificates from `testpki`, creates a repository, a data snapshot laid out like stage 6
(`/data/volumes/<v>`, `/data/binds<path>`) and a metadata snapshot holding a bundle, and uses
`restic/restic:0.20.0` plus the read-only mounted test binary as the helper image. Every object is
named `${FW_IT_PREFIX:-fw-it-restore}-*` and removed at the end.

Checked on Engine 29.10 (11 Dec, `FW_IT_PREFIX=wa10-fx`, all passed; 12 subtests): volume create, existed and
conflict; network create, existed (engine-chosen gateway ignored) and conflict, a network made by
hand without labels `existed` + `labels_differ`; restore into a new
volume through mutual TLS with `--no-lock` and the restricted profile, manifest identical to the
source including the root (owner 999, mode 0700); `target_not_empty`, `in_use`,
`used_outside_stack`; in-place restore after changes (extra files deleted, identical again);
`source_missing`; wrong password → `repository`; a bind folder restored in place, identical;
restart policy `on-failure:4` → "no" → back; image check (`present`) and `definition_missing` on a
data snapshot; recreate from the description (restart policy and Compose labels kept, running),
`stack_exists` on a second try; recreate with Compose 5.8.0 (files written to a new working
directory, `.env` applied, working-dir label right), then `files_differ` after a local edit; the
pull test against a refused local registry (`unavailable`/`unreachable`, with and without pull);
recreate from a real description built with `definition.DescribeContainer` (user network with
alias and fixed address, healthcheck, restart policy, a sidecar in the first container's network
namespace): the description read again after the recreate is byte-identical; with the
repository server paused, a cancel and a 5 s timeout end through SIGINT inside the stop grace,
and a service container that ignores SIGINT is killed and removed after a 2 s grace; no service
container left.

## Evidence (stage 10 checks, `spikes/stage10/`)

Scripts only (results here): every object `wa10-*`, removed at the end; Engine 29.10, 10 Dec.

**R1 – restore profile** (`r1-restore-profile.sh`, restic 0.20.0). Profile: read-only root, tmpfs
`/tmp`, `no-new-privileges`, no network, `CapDrop ALL` plus `CAPS`, `--no-lock --no-cache --json
restore <id>:/data/volumes/<src> --target /restore/target --delete`, repository read-only. Fixture:
owners 70, 1234, 2000, modes 0750/0700/0400/0000/2755, symlink, hard link, FIFO, old mtime; the
target held other files and a 0777 root.
- Below the root: content, type, mode, owner, size, mtime, symlink target, link count identical;
  `--delete` removed the 3 extra entries.
- The target root keeps its own owner, mode and times (`777 0:0` instead of `750 70:70`). With the
  root fix from `ls --json` (first `node` line, `mode` in Go `FileMode` bits) everything is identical.
- Capabilities: without `FSETID` the setgid bit is lost; without `DAC_OVERRIDE` the second restore
  exits 1; `CHOWN DAC_OVERRIDE FOWNER FSETID` identical.
- `--json` gives `status` lines and one `summary` (`total_files, files_restored, files_skipped,
  files_deleted, total_bytes, bytes_restored, bytes_skipped`, zero values omitted); `--quiet` keeps
  only the summary.
- Codes (stderr JSON `exit_error`): missing subfolder 1 (`path ...: not found`); `ls --json` of a
  missing directory exit 0 with no node; `dump` of a missing file 1 (`not found in snapshot`);
  wrong password 12; no repository 10; unknown snapshot 1; unreachable REST server: retries
  (credentials in the URL masked as `***`) until stopped (130).

**R2 – Compose adoption** (`r2-compose-adoption.sh`, Compose 5.8.0 standalone). A volume and a
network created through the Engine with the Compose project and volume/network labels (network with
the same subnet) are used by `up -d` with no warning; one network remains. `up -d --no-build` with a
missing build-only image exits 1 and builds nothing.

## Integrator notes

0. **Stop and start of a stack (blocking for modes 1 and 3).** The stage 6 protocol additions
   define no standalone stop or start operation: stop and start exist only inside the backup.
   Mode 1 (steps 3 and 5) and mode 3 (step 1, and the "back to the old node" restart) need them as
   operations (specification: "Ferma stack, avvia stack" in the fixed operations), with the
   journal and the guaranteed-restart rule. Until then only modes 2 and 3 without a running
   origin run end to end.
1. **Dispatcher hook** (`ops.go`): `Dispatcher.Restore` handles `restore.*` before the fast-read
   switch, forwards `Cancel`, and `ResyncEntries` feeds `channel.go`'s `Resync` (optional interface,
   three lines). When stage 6's long-operation slot lands, restore and backup must share one slot
   (one long operation per node): replace `Executor.admit`'s own slot with it.
2. **Journal:** (fixer, 11 Dec) accepted restore ids are recorded on disk before
   `OperationAccepted` (`<state>/restore-ids/<sha256 of the id>`, kept 7 days, far beyond any
   delivery deadline): after an agent restart a resent id is a `DUPLICATE`, never run again; a
   record that cannot be written refuses the operation (`BUSY`). Still open: restore results live in memory. Move them to the stage 6 journal (kind
   `restore.*`, no secrets) so an agent restart still reports them; the protocol field
   `JournalEntry.restore_result` stays. Set stage 6's `JournalEntry.type` (field 201) on the
   restore entries when merging (not in this branch). The restart-policy record (resolved point
   18) may move into that journal too.
3. **restic in the agent image** is added by stage 6 (`ResticBinary = /usr/local/bin/restic`; align
   the path). The helper subcommand is `restore-helper`; stage 6's backup helper can share
   `resticEnv`.
4. **Metadata snapshot:** the stage 6 central writer must put the bundle at
   `/ferryway/definition/bundle.json` (resolved point 3).
5. **Log lines:** restore operations send `Progress` only; route their step messages through the
   stage 6 `LogLines` sequence when it exists.
6. **Health rule:** swap `waitUp` for the stage 6 rule (10 s stability window) when merged.
7. **Service container labels:** restore and the stage 6 backup both use
   `io.ferryway.component=service` and `io.ferryway.operation=<id>`; restore adds
   `io.ferryway.restore=true` and its start sweep (resolved point 21) keys on it, so it never
   removes a backup container. Merging the two sweeps into one is optional.
8. **Heartbeat:** `current_operation_id` now reports the running restore (optional interface in
   `channel.go`); stage 6 must report the backup the same way.
9. **Spike report:** the stage 10 tool checks have scripts only (`spikes/stage10/`); their
   results are in "Evidence" above.
10. **Agent-written definition.** The host-access rule (point 24) stops host takeover through a
    recreate, not the choice of image and command. Closing that needs the definition written by
    the agent into its own data snapshot at backup time (or signed by it), read back by the
    recreate instead of the central-written metadata snapshot.

Integration on the main line (stages 6 and 10 together):

- Note 1: done. `ops.Dispatcher` routes `backup` to the backup executor and `restore.*` to the
  restore executor; both take the node's one long-operation slot (`internal/longslot`), so a
  backup and a restore never run at once (the second gets BUSY). Cancel goes to both.
- Note 3: done. The agent image has restic 0.20.0 at `/usr/local/bin/restic` (stage 6).
- Note 8: done. The heartbeat reports the running backup, or else the running restore.
- Resync lists the backup journal entries, then the restore entries.
- The restore service container takes the stage 4 service-container profile (`svc`: seccomp
  without `open_by_handle_at`/`name_to_handle_at`, process limit) without its memory limit
  (restic's memory grows with the repository index); the backup service container gets the
  same seccomp profile.
- Still open: notes 0, 2, 4 (checked when the central restore is built), 5, 6, 7 (optional)
  and 10.

## Owner questions (defaults adopted)

1. **Bind folders in a restore.** The specification speaks of volumes; copies also hold bind
   folders (included by default, 10 Dec). Default: they are restored to the same host path, with
   the same rules as volumes (not in use, confirmation when not empty); single-file binds are not
   restored (download the definition and the copy instead).
2. **Portainer stack restored on a node without Portainer.** Its file has no working directory on
   the node. Default: recreated from the Docker description saved in the same copy (Compose labels
   kept); the Portainer file stays downloadable. Alternative: write it to a folder chosen by the
   user.
3. **Name of new volumes (mode 2).** Default `<volume>-restore-<yyyymmdd-hhmm>`, editable before
   starting.
4. **Recreating containers with host-level access** (point 24). A compromised central could put
   privileged settings in the copy. Default: refused on every node (`unsafe_setting`, settings
   listed), so a stack that needs them (VPN with `NET_ADMIN`, monitoring with `/proc`, a reverse
   proxy with the Docker socket) is recreated by hand from the downloaded definition.
   Alternative: an opt-in set on the node itself (agent configuration), never from the central.

5. **Device nodes and setuid files in a host-directory restore** (point 29). Default: the
   source is refused before anything is written; restore it into a named volume, or by hand.
   Alternative: restore it with the bits cleared and the device nodes skipped, listed in the
   result.

## Open technical points

0. **Protected paths are a judgment call** (point 19). `/etc/<app>`, `/home/<user>/<folder>`
   and the other allowed trees are accepted as restore targets with `--delete`; the `/etc` deny list
   cannot be complete.

1. Device nodes, ACLs and extended attributes in volumes: not in R1's fixture.
2. Engine 28 (API 1.48): every call used exists at 1.48 per the API reference
   (https://docs.docker.com/reference/api/engine/version/v1.48.yaml); not run on a real Engine 28.
3. The service container joins the agent's networks; a custom agent network setup (several
   networks, `container:` mode) is covered by the code, tested only with one user network.
