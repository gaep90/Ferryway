# Stage 4 design – inventory, definitions, Portainer

Contract for stage 4. Behaviour source: specification sections "Agente" (scoperta degli stack,
cartelle in bind, operazioni fisse), "Definizioni degli stack", "Backup" (riconoscere i database),
"Installazione e configurazione" (aggiungere un nodo con Portainer), "Centrale" (ruoli, azioni con
2FA ripetuta), "Sicurezza". Message schema: `proto/ferryway/agent/v1/channel.proto` (only additions,
listed below). Evidence: `spikes/stage4/REPORT.md` (K1–K13, scripts and logs in `spikes/stage4/`),
`spikes/stage0/REPORT.md` (C5, C8, E1, E3), and the drafting checks D1–D5 at the end of this file.
Claims are marked with their evidence; anything without evidence is listed under "Open questions".

## Scope

In: inventory operation and typed `Inventory` message; stacks and components in the catalogue;
include/exclude per component; "contains a database" flag; read-definition operation (Compose files,
`.env`, Docker description); drift flags; versioned encrypted definitions with masked diff and
step-up reveal; Portainer instances, environment matching, Portainer stack files; agent
installation through Portainer; web pages; tests. Closes acceptance test P1 (Portainer part).
Out: backup, stop/start order execution (stage 6 uses the `depends_on` data collected here), image
export, migration checks, definition recreation, live-update WebSocket.

## Protocol additions (`channel.proto`)

Protocol version stays 1: everything below is an addition, nothing is released yet, and an agent
from stage 3 answers the new operation types with `REJECT_REASON_UNKNOWN_TYPE` (the UI shows
"agent outdated"). Existing fields keep their numbers; `Inventory.payload = 3`,
`Operation.params = 4` and `OperationResult.payload = 4` stay declared and are never set from
stage 4 on (the lines are not edited).

```proto
// Add to message Inventory (after payload = 3):
  string operation_id = 4;        // set when the inventory answers an "inventory" operation
  uint32 chunk_index = 5;         // 0-based
  uint32 chunk_count = 6;         // >= 1; the central assembles chunks by inventory_id
  InventoryHost host = 7;         // chunk 0 only
  repeated InvStack stacks = 8;
  repeated InvVolume volumes = 9;
  repeated InvNetwork networks = 10;
  repeated InvImage images = 11;
  uint32 excluded_ferryway_containers = 12;
  repeated string warnings = 13;  // short, never secrets

// Add to message Operation (after params = 4):
  oneof typed_params {
    InventoryParams inventory = 5;
    ReadDefinitionParams read_definition = 6;
  }

// Add to message OperationResult (after payload = 4):
  oneof typed_result {
    InventoryResult inventory = 5;
    DefinitionResult definition = 6;
  }

// New messages.
message InventoryHost {
  string docker_root_dir = 1;     // "DockerRootDir" of docker info
  string image_store = 2;         // "containerd" or the graph driver name
  string api_version = 3;         // negotiated
}

message InvStack {
  string key = 1;                 // "compose:<project>" | "container:<name>"
  StackKind kind = 2;
  string name = 3;                // project label, or container name without "/"
  repeated InvContainer containers = 4;
}

enum StackKind {
  STACK_KIND_UNSPECIFIED = 0;
  STACK_KIND_COMPOSE_PROJECT = 1;
  STACK_KIND_SINGLE_CONTAINER = 2;
}

message InvContainer {
  string id = 1;
  string name = 2;                // without leading "/"
  string image_ref = 3;           // Config.Image, as given
  string image_id = 4;            // .Image
  string state = 5;               // State.Status
  string health = 6;              // "" (no healthcheck) | starting | healthy | unhealthy
  string restart_policy = 7;      // no | always | unless-stopped | on-failure
  uint32 restart_max_retries = 8;
  int64 created_unix_ms = 9;
  ComposeLabels compose = 10;     // unset when the container has no com.docker.compose.project
  repeated InvMount mounts = 11;
  repeated string networks = 12;  // network names
  string network_mode = 13;       // HostConfig.NetworkMode, "container:<id>" rewritten to "container:<name>"
  repeated PublishedPort ports = 14;
}

message ComposeLabels {
  string project = 1;
  string service = 2;
  string working_dir = 3;
  repeated string config_files = 4;   // label split on ","
  string environment_file = 5;        // "" when the label is absent
  uint32 container_number = 6;        // 0 when absent (one-off)
  bool oneoff = 7;
  repeated ComposeDependency depends_on = 8;  // sorted by service
  string config_hash = 9;
  string compose_version = 10;        // "" for Portainer stacks (K3)
  repeated string environment_files = 11; // environment_file split on ",", label order
}

message ComposeDependency {
  string service = 1;
  string condition = 2;           // service_started | service_healthy | service_completed_successfully
  bool restart = 3;
}

message InvMount {
  MountType type = 1;
  string source = 2;              // host path (bind) or volume name (volume)
  string destination = 3;
  bool read_only = 4;
  string propagation = 5;
  bool system_path = 6;           // bind on the fixed exclusion list
  string system_reason = 7;       // which list entry matched
}

enum MountType {
  MOUNT_TYPE_UNSPECIFIED = 0;
  MOUNT_TYPE_BIND = 1;
  MOUNT_TYPE_VOLUME = 2;
  MOUNT_TYPE_TMPFS = 3;
  MOUNT_TYPE_OTHER = 4;
}

message PublishedPort {
  string host_ip = 1;
  uint32 host_port = 2;
  uint32 container_port = 3;
  string protocol = 4;            // tcp | udp | sctp
}

message InvVolume {
  string name = 1;
  string driver = 2;
  string scope = 3;
  int64 created_unix_ms = 4;
  string compose_project = 5;     // label com.docker.compose.project
  string compose_volume = 6;      // label com.docker.compose.volume
  VolumeKind kind = 7;
  string bind_device = 8;         // Options.device, BIND_BACKED only
  bool anonymous = 9;             // 64-hex name
}

enum VolumeKind {
  VOLUME_KIND_UNSPECIFIED = 0;
  VOLUME_KIND_LOCAL = 1;
  VOLUME_KIND_BIND_BACKED = 2;    // local, type=none, o=bind
  VOLUME_KIND_NFS = 3;            // local, Options.type nfs or nfs4
  VOLUME_KIND_CIFS = 4;           // local, Options.type cifs
  VOLUME_KIND_PLUGIN = 5;         // driver other than local
}

message InvNetwork {
  string id = 1;
  string name = 2;
  string driver = 3;
  string scope = 4;
  bool internal = 5;
  bool attachable = 6;
  bool enable_ipv6 = 7;
  string compose_project = 8;
  string compose_network = 9;
  repeated IpamPool ipam = 10;
  string parent = 11;             // Options.parent (macvlan/ipvlan), "" otherwise
}

message IpamPool {
  string subnet = 1;
  string gateway = 2;
  string ip_range = 3;
}

message InvImage {
  string id = 1;
  repeated string repo_tags = 2;
  repeated string repo_digests = 3;
  ImageOrigin origin = 4;
  int64 created_unix_ms = 5;
  int64 size_bytes = 6;
}

enum ImageOrigin {
  IMAGE_ORIGIN_UNSPECIFIED = 0;
  IMAGE_ORIGIN_UNKNOWN = 1;       // no Identity (API < 1.53, commit, import, classic store)
  IMAGE_ORIGIN_PULLED = 2;        // Identity.Pull present
  IMAGE_ORIGIN_BUILT = 3;         // Identity.Build present
}

message InventoryParams {}

message ReadDefinitionParams {
  string stack_key = 1;           // InvStack.key from the latest inventory; nothing else
  bool read_compose_files = 2;    // false for stacks matched to a Portainer stack
  // Per-service config-hash labels are re-read by the agent; no path ever comes from the central.
}

message InventoryResult {
  string inventory_id = 1;
  uint32 chunk_count = 2;
}

message DefinitionResult {
  string stack_key = 1;
  string working_dir = 2;         // labels of the most recently created container
  repeated string config_files = 3;
  string environment_file = 4;
  bool working_dir_mixed = 5;     // containers of the project disagree (K2)
  repeated DefinitionFile files = 6;
  repeated string missing_files = 7;
  DefinitionDrift drift = 8;
  repeated ServiceHash service_hashes = 9;
  bytes docker_description = 10;  // normalised JSON, see "Docker description"
  string compose_version = 11;    // Compose used by the helper
  repeated string warnings = 12;
  repeated string environment_files = 13; // the label split on ",", label order
}

message DefinitionFile {
  string path = 1;                // absolute host path
  FileRole role = 2;
  bytes content = 3;
  string sha256 = 4;              // hex of content
  int64 mtime_unix_ms = 5;        // informational, never hashed
}

enum FileRole {
  FILE_ROLE_UNSPECIFIED = 0;
  FILE_ROLE_COMPOSE = 1;          // config_files entry
  FILE_ROLE_DOTENV = 2;           // <working_dir>/.env
  FILE_ROLE_ENV_FILE_LABEL = 3;   // environment_file label (--env-file)
  FILE_ROLE_SERVICE_ENV_FILE = 4; // env_file of a service, inside working_dir
}

message ServiceHash {
  string service = 1;
  string label_hash = 2;
  string current_hash = 3;        // "" when it could not be computed
  string deployed_compose_version = 4;
  bool not_deployed = 5;          // in the files (config --hash), no container
}

enum DefinitionDrift {
  DEFINITION_DRIFT_UNSPECIFIED = 0;
  DEFINITION_DRIFT_NONE = 1;
  DEFINITION_DRIFT_NEWER = 2;     // files differ from what the containers run
  DEFINITION_DRIFT_MOVED = 3;     // a config file is missing
  DEFINITION_DRIFT_UNKNOWN = 4;   // could not compare (see rules)
  DEFINITION_DRIFT_NOT_APPLICABLE = 5; // single container or read_compose_files = false
}
```

- `Operation.type` values: `inventory`, `definition.read`. Both are fast reads: never queued
  behind a long operation and never refused because one is running. At most 2 fast reads run per
  node; a third is answered `BUSY` and the central retries after 5 s. Deadlines: inventory 60 s, definition.read 120 s.
- Duplicate ids: the agent keeps the last 1000 operation ids in memory and answers
  `REJECT_REASON_DUPLICATE` (fast reads do not use the on-disk journal).
- Inventory flow: `Operation{inventory}` → `OperationAccepted` → one or more `Inventory` frames with
  `operation_id` set → `OperationResult{SUCCEEDED, inventory{inventory_id, chunk_count}}`. The agent
  also sends `Inventory` unsolicited (empty `operation_id`) after `Resync` on every connection and
  every 10 minutes.
- Sizes (frame limit 4 MiB): an `Inventory` chunk is at most 3 MiB encoded; the agent splits stacks,
  volumes, networks and images across chunks; the central drops an incomplete set after 60 s.
  `DefinitionResult`: each file ≤ 1 MiB, all files ≤ 2 MiB, `docker_description` ≤ 1 MiB; over a
  limit the operation fails with detail `definition_too_large` and names the file (path only).
- The central never logs frame bodies; agent logs never contain file content, labels, env values
  or volume options.

## Agent (Go)

### Packages

`internal/ops` (dispatch of `Operation`, accept/reject, duplicate ids, fast-read slots),
`internal/inventory` (collection, grouping, exclusions, system paths),
`internal/definition` (label resolution, normalised Docker description, helper invocation),
`internal/svc` (service container runner, reused by backup later),
`cmd/ferryway-agent definition-helper` (subcommand run inside the service container).

### Inventory collection

- Calls: container list (`all=true`) + inspect per container, volume list + inspect, network list
  + inspect, image list + inspect for images used by containers, info. The client negotiates the
  API version (stage 3); support from 1.48 (Engine 28.0, K7; K8 ran a real Engine 28.0.4: the
  agent's client module `moby/client` v0.6.4 negotiates 1.48 and decodes every call above, and
  every field this section uses is present). Parsers treat missing keys as empty (K7: at 1.57
  empty image `Config` fields are omitted; at 1.48 `Identity` is missing).
- Engine 28 differences that matter (K8): no `ImageManifestDescriptor` and no image `Descriptor`
  (classic store); the image `Id` differs from the `RepoDigests` digest there and equals it on
  the containerd store, so image identity across nodes uses `RepoDigests`, never `Id`; a network
  created without a gateway reports none (`IpamPool.gateway` stays empty, never invented).
  `InventoryHost.image_store` is `containerd` when `DriverStatus` has
  `driver-type=io.containerd.snapshotter.v1`, else `Driver`.
- Grouping (specification, "scoperta degli stack"): containers with `com.docker.compose.project`
  form one `COMPOSE_PROJECT` stack per project; every other container is a `SINGLE_CONTAINER`
  stack keyed by name. A `docker run` container has no Compose labels (K1).
- One-off containers (`com.docker.compose.oneoff=True`, K1) are reported in their project with
  `oneoff`; the central lists them but never counts them for stop/start or health.
- `depends_on` is parsed from `service:condition:restart` entries and sorted (K1: order unstable;
  `required: false` is not recorded, so it is not available).
- `config_files` is split on `,` (K1). So is `environment_file`: several `--env-file` flags give
  one label joined with `,` in flag order (checked with Compose 5.7.1 and 5.8.0, agent
  integration test); the raw label stays in `environment_file`, the list goes in
  `environment_files`. A path containing a comma (an entry that is not absolute after the
  split) is reported as a warning and the stack's definition read falls back to Docker only.
- Mounts: from the top-level `Mounts[]` (covers `-v` and `--mount`, K4). Volume kinds from
  `Driver` and `Options.type` (K4); `Options` other than `type` and the bind-backed `device` are
  never sent (K4: a CIFS password is readable in `Options`). Anonymous volume = 64-hex name (K4).
- Images: `origin` from `Identity` (K5, API ≥ 1.53): `Build` present → `BUILT`, else `Pull`
  present → `PULLED`, else `UNKNOWN`. `RepoDigests` is not used as a signal (K5). `BUILT` is a hint
  only: the "built locally" decision belongs to phase 2 (open question 8).
- Labels other than `com.docker.compose.*` are not sent (they can hold credentials); full labels,
  env and options are in the Docker description, which is a definition.

### Excluding Ferryway containers

- New image label `io.ferryway.component` (`agent` in `deploy/agent/Dockerfile`, `central` in
  `deploy/central/Dockerfile`); image labels are part of the container's `Config.Labels` (K1).
  Also set explicitly: `--label io.ferryway.component=agent` in the enrolment command, `Labels` in
  the Portainer create body, `io.ferryway.component=service` on every service container, and
  `labels:` on the `caddy` service in `deploy/central/compose.yaml`.
- Every container carrying `io.ferryway.component` is excluded and counted in
  `excluded_ferryway_containers`.
- Agents built before the label exist: the agent also excludes its own container, found by
  inspecting the container named by its hostname (D5: the default hostname is the first 12 hex
  of the container ID). If that lookup fails (custom `--hostname`), a warning is reported.

### System bind paths (fixed list, specification "cartelle in bind")

Paths are cleaned (`filepath.Clean`) and a leading `/var/run` is read as `/run`.

| Entry | Match |
| --- | --- |
| `/` | exact |
| `/proc`, `/sys`, `/dev`, `/run` (covers the Docker socket) | the path or below it |
| `/etc/localtime`, `/etc/timezone`, `/etc/hosts`, `/etc/hostname`, `/etc/resolv.conf` | exact |
| `DockerRootDir` from info (default `/var/lib/docker`) | the path or below it |

A match sets `system_path` and `system_reason`. The list is a constant in the agent, mirrored in
the central only for display. `/var/lib/containerd` is not on it (owner decision of 11 Dec: it
is not a system folder, so a bind on it can be backed up); the definition helper refuses to
mount it all the same (below).

A local volume of kind `BIND_BACKED` whose `device` matches the list is locked like such a bind
(`system_path`, reason of the matching entry): it would copy the same directory.

### Read definition

1. Resolve `stack_key` against live containers (names must belong to the inventory; unknown key →
   `REJECT_REASON_INVALID`). Labels come from the most recently created non-one-off container; if
   containers disagree on `working_dir`, set `working_dir_mixed` (K2: after a move and `up`, only
   recreated containers carry the new labels).
2. Build the Docker description (below) for every container of the stack (one-off `compose run`
   containers left out unless the stack has nothing else) and the volumes and
   networks they use. Always, whatever `read_compose_files` says.
3. If `read_compose_files` and the stack is a Compose project, run the helper in a service
   container:
   - image: the agent's own image ID; `--network none`; no Docker socket; read-only rootfs;
     `CapDrop ALL` + `CapAdd DAC_READ_SEARCH` (K12: lists and reads 0600/0400/0000 files and 0700
     directories of any owner, cannot write the read-only mount; `CapDrop ALL` alone cannot);
     `no-new-privileges`; tmpfs `/tmp` (`noexec`); memory 512 MiB, 256 pids; label
     `io.ferryway.component=service`; name `ferryway-svc-<first 8 of operation id>-<6 hex>`.
   - seccomp: Docker's default profile allows `open_by_handle_at` whenever `CAP_DAC_READ_SEARCH`
     is granted (`github.com/moby/profiles/seccomp` `DefaultProfile`), and that call opens any
     inode of a filesystem backing a bind mount, outside the mounted directory. A custom profile
     replaces the default one (Docker docs, "Seccomp security profiles"), so the helper gets the
     default profile from the pinned module v0.3.0 with `open_by_handle_at` and
     `name_to_handle_at` removed (EPERM). The agent integration test checks it on Engine 28.0.4:
     `name_to_handle_at` succeeds with the default profile and both calls fail with the helper's
     (on Linux 7.0 the kernel already refused `open_by_handle_at` in containers, even privileged).
   - refused mounts: a mount on the system list (with the node's real `DockerRootDir` from
     `docker info`, not the default), under `/var/lib/containerd`, or holding any of these
     (`/var`, `/var/lib`, `/etc`: a bind exposes everything below it) → no helper, warning
     `compose_path_is_system_path`, drift `UNKNOWN`. The check is lexical: the agent does not see
     the host's file system, so a host symlink (`/srv/app -> /`) is resolved by the Engine only.
   - mounts: `working_dir`, and the directory of every `config_files` entry and of every
     `environment_files` entry outside it, each with `Type: bind`, read-only, at the **same
     absolute path** (D2: another path changes the hash of services with relative binds). `--mount`
     style (`HostConfig.Mounts`) so a missing host path fails instead of being created (K4: `-v`
     creates a missing path as a directory). A missing directory → those files are `missing`.
   - `HostConfig.LogConfig.Type = none`; the agent attaches to stdin/stdout before start, sends the
     request as one JSON line on stdin, reads one JSON document on stdout (D4: output reaches the
     attached stream and is not kept by the log driver). Removed after reading; 60 s timeout.
4. Helper steps (inside the service container):
   - read every `config_files` entry, `<working_dir>/.env` when present (K1: the default `.env`
     leaves no label), and every `environment_files` entry; only regular files; size limits above.
   - `docker-compose -p <project> --project-directory <working_dir> -f <each config file>
     [--env-file <each environment_files entry>] config --hash '*'`, run from `/`; output lines `<service> <hash>`
     (D1; K13: the standalone Compose 5.8.0 binary in a scratch image, with exactly this profile
     and the files owned by another uid with `.env` 0600, gives hashes equal to the labels, with
     and without `--env-file`, also with `HOME` and `DOCKER_CONFIG` pointing nowhere; the agent
     integration tests repeat it on the agent image).
   - `docker-compose ... config --format json --no-interpolate` → `services.*.env_file[].path` (absolute, D3); the
     files under `working_dir` are read as `SERVICE_ENV_FILE`; others are listed in `warnings`
     (specification: env files are saved when inside the working directory).
   - build-only services (`build:` without a usable pulled image) are reported in `warnings` as
     "built locally"; build contexts are never read.
   - services whose `scale` or `deploy.replicas` is `0` or not a literal number are reported as
     "may not run": `config --hash '*'` lists them (Compose 5.8.0, checked) but `up` starts no
     container. Profile-gated services are not listed by `config --hash '*'` (checked).
   - a service listed by `config --hash` with no (non-one-off) container and not "may not run"
     is added to `service_hashes` with `not_deployed` and warning `service_not_deployed:<name>`:
     it was added to the files and not started, so the files differ from what runs.
5. Drift (K2), per stack; the first matching row wins:

   | # | Condition | Drift |
   | --- | --- | --- |
   | 1 | single container, or `read_compose_files = false` | `NOT_APPLICABLE` |
   | 2 | any `config_files` entry missing (K2: enough to detect a move) | `MOVED` |
   | 3 | helper failed, no service, or any service without `current_hash` or (deployed services) with empty `deployed_compose_version` | `UNKNOWN` |
   | 4 | some deployed service has `current_hash != label_hash` and a `deployed_compose_version` with another major version than the helper's | `UNKNOWN`, warning `compose_version_differs` |
   | 5 | some deployed service has `current_hash != label_hash`, or some service is `not_deployed` | `NEWER` |
   | 6 | otherwise | `NONE` |

   - Row 4 (K8): Compose 5.8.0 does not reproduce the hash of an unchanged service with a relative
     bind deployed by Compose 2.35.0 (Engine 28 hosts often run Compose 2.x), so a mismatch across
     major versions proves nothing. Equal hashes still give `NONE`.
   - A `NEWER` where the deployed version of a differing service differs from the helper's
     (same major) carries warning `compose_version_differs` (K2: 5.0.1 and 5.7.1 deployments hash
     equal to 5.8.0; K8). Versions are compared without a leading `v`. The central applies the
     same table (`definitions/drift.py`) to answers without a drift; both test the same cases.
   - mtime is never used (K2: false positives on `touch`, comments, and after partial recreation).
     This replaces the specification's "file modified after the containers were created" test with
     "files differ from what the containers run" (owner decision of 10 Dec, open question 15).
6. Compose in the agent image: pinned **5.8.0** (K2: 5.0.1 computes wrong hashes for services
   with `env_file`; 5.7.1 and 5.8.0 correct), shipped as the standalone binary
   `/usr/local/bin/docker-compose` (copied from `docker/compose-bin:v5.8.0`, which has
   linux/amd64 and linux/arm64 and is byte-identical to the release asset, K13) and called
   directly. No Docker CLI: the binary needs no `HOME`, config dir or `DOCKER_HOST` (default
   `unix:///var/run/docker.sock`, used later for recreation) (K13). Cost: +32.8 MiB amd64,
   +30.7 MiB arm64 uncompressed (11.2 / 10.0 MiB gzip); the static CLI would add another
   33.0 / 31.0 MiB (K13). The same file also answers the CLI plugin protocol.

### Docker description (normalised, used for hashing and as fallback definition)

JSON, keys sorted, UTF-8, produced by the agent:

- containers (sorted by name): `Name`; `Image` (ID) and `Config.Image`; `Config` without
  `Hostname` when it equals the ID prefix (D5); `HostConfig` (includes `Binds` and `Mounts`, K4);
  `NetworkSettings.Networks.<name>` reduced to `IPAMConfig`, `Aliases`, `DriverOpts`.
- container references made recreate-stable: `container:<id>` in `NetworkMode` (K6: a Compose
  `network_mode: service:x` is stored that way), `PidMode`, `IpcMode` and `VolumesFrom` entries
  are rewritten to the container name; any other string equal to a container ID or its 12-hex
  prefix (aliases included) is replaced by the container name.
- dropped: `Id`, `Created`, `State` (health included; K6: `State.Health` is null without a
  healthcheck), `Path`, `Args`, `RestartCount`, `*Path` files, `Mounts` (derived), `GraphDriver` /
  `Storage`, `SizeRw`, other `NetworkSettings`.
- a test recreates every container of a fixture stack with the same config (plus `restart`) and
  requires identical bytes; anonymous volumes (64-hex names, K4) are the known exception and are
  reported in `warnings`.
- label `com.docker.compose.depends_on` rewritten with entries sorted (K1).
- volumes: `Name`, `Driver`, `Options`, `Labels`, `Scope`; networks: `Name`, `Driver`, `Scope`,
  `Internal`, `Attachable`, `EnableIPv6`, `IPAM`, `Options`, `Labels`.
- Contains secrets (env, options): only on the channel and encrypted at rest.
- Complete for a standalone `docker run` container on Engine 28.0.4 at API 1.48 too (K8: `Config`,
  `HostConfig` with restart policy, ports and binds, `Mounts`, per-network `IPAMConfig`/`Aliases`/
  `DriverOpts`, health); Compose 2.x puts binds in `HostConfig.Mounts`, 5.x in `HostConfig.Binds`
  (K8), both kept.

## Central

### Packages

`inventory/` (frame assembly, validation, upsert, matching, schedule of definition reads),
`definitions/` (bundle, HMAC, versions, masking, diff), `portainer/` (client, instances, sync,
agent install), `operations/` (minimal dispatch for fast reads), `stacks/` (database flag),
`api/stacks.py`, `api/definitions.py`, `api/portainer.py`.

### Data model (new)

- `Operation` (minimal; later stages add steps, locks and the queue): id (uuid7, also the wire
  id), type, node_id, stack_id (nullable), status (`pending` | `sent` | `running` | `succeeded` |
  `failed` | `cancelled` | `skipped` | `unknown`), requested_by (user id or `system`), deadline_at,
  created_at, started_at, finished_at, detail (safe text).
- `NodeInventory`: node_id (unique), inventory_id, taken_at, received_at, content (JSON of the
  assembled inventory; no secrets by construction), host fields.
- `Stack`: id (stable, survives migration), node_id, key (unique with node_id among non-deleted),
  kind (`compose` = Compose project from files | `portainer` = Compose project matched to a
  Portainer stack | `container` = standalone container, owner decision of 10 Dec), name, status (`present` | `missing`), first_seen_at, last_seen_at,
  portainer_instance_id, portainer_stack_id (nullable), definition_source (`portainer` |
  `compose_files` | `docker`), definition_drift, definition_flags (JSON: `working_dir_mixed`,
  `portainer_unreachable`, `portainer_hint`, warnings codes), definition_read_at,
  definition_signature, definition_attempt_at, definition_attempt_signature,
  definition_failed_reads (reads requested since the last successful one),
  has_database_detected (bool), has_database_override (nullable bool), max_downtime_minutes (30),
  health_timeout_minutes (5), deleted_at.
- `Component`: id, stack_id, kind (`container` | `volume` | `bind` | `network` | `image`), key
  (container name, volume name, cleaned host path, network name, image reference or ID; unique with
  stack_id and kind), docker_id, summary (JSON from the inventory), present, first_seen_at,
  last_seen_at, included_override (nullable bool), locked_reason (`system_path` | `network_volume`
  | `ferryway`, nullable). Effective `included` = locked → false; else override; else true
  (specification: binds included by default, decided 10 Dec). Phase 1 accepts an override for
  `volume`, `bind` and `image` (owner decision of 10 Dec, open question 15); containers and
  networks are informational.
- `DefinitionVersion`: id, stack_id, version (int, from 1, unique with stack_id), source,
  content (encrypted, AAD as stage 2), content_hmac (HMAC-SHA256 with HKDF label
  `ferryway/v1/definition-hmac`, hex), size_bytes, drift, compose_version, operation_id,
  created_at. A row is written only when `content_hmac` differs from the stack's latest version.
- `PortainerInstance`: id, name (unique), url, api_key (encrypted), pinned_cert_pem (nullable,
  the certificate Portainer presented, confirmed by the admin; K11), ca_pem (nullable, the
  admin's own CA; hostname verified), allow_http (bool, default false), version, last_ok_at,
  last_error, created_at. At most one of pinned_cert_pem and ca_pem is set.
- `Node` uses the stage 3 columns `portainer_instance_id`, `portainer_endpoint_id`, plus
  `portainer_match` (`matched` | `none` | `duplicate_engine_id`, or null when not compared:
  no instance registered, the node's instance just removed, or a node not matched yet).
- `EnrollmentToken` gets `portainer_instance_id`, `portainer_endpoint_id` (nullable).

### Inventory processing

- Validate every chunk (counts ≤ 5000 per list, strings ≤ 4096 bytes), assemble, then one
  transaction: upsert stacks and components by key, mark absent ones `missing` (never deleted
  automatically), store `NodeInventory`. An inventory taken before the stored one and arriving
  within 5 minutes of it (two inventories completing out of order) is not applied; later, it
  is (an agent clock stepped back must not block inventories).
- Standalone containers keep their stack by container ID first, then by name: renames, swaps
  and chains within one inventory follow the container (re-keyed in two steps for the unique
  index); a container recreated with the same name and a new ID keeps the stack by name. A
  `missing` stack holding a name now taken by another container's stack is re-keyed
  `container:<name>@<12 hex of its last container ID>`.
- Volumes and networks are attached to a stack through container mounts and network names; a
  volume or network with a Compose project label whose project has no container stays unattached
  (shown on the node page).
- Excluded components: binds with `system_path` → `locked_reason=system_path`; NFS/CIFS/plugin
  volumes → `network_volume` (specification: not copied, recreated from the definition).
- Definition reads are scheduled for a stack when it is new, when the `(service,
  config_hash)` pairs, one per non-one-off container (Compose: scaling a service changes them),
  or the container `(ID, name)` (standalone: a rename changes the saved description) changed
  since the last read, when the user asks (the current signature is
  recorded then too), and every 24 h. At most one open read per stack (creation serialised in
  the central; a version-number conflict fails the read with `definition_conflict`). After 3
  reads in a row that did not succeed for the same signature, the next waits until the
  signature changes or 24 h after the last attempt. Finished `inventory` and `definition.read`
  operations are deleted after 30 days (hourly maintenance); other operation types are kept.
- Node inventory older than 30 min → "inventory stale" on the node.

### "Contains a database" (specification, "riconoscere i database")

- Image reference normalised: lower-case; digest and tag removed; registry host removed (first
  component containing `.` or `:` or equal to `localhost`); `library/` removed.
- Match: last path component equals an entry, or starts with entry + `-`; full-path entries match
  the whole remainder. Built-in list (module constant, extendable with setting
  `stacks.database_images_extra`): postgres, postgresql, postgis, pgvector, timescaledb, mysql,
  mariadb, percona, percona-server, mongo, mongodb, redis, valkey, keydb, couchdb, couchbase,
  cassandra, scylla, neo4j, memgraph, influxdb, questdb, clickhouse, elasticsearch, opensearch,
  cockroach, arangodb, rethinkdb, etcd, rabbitmq, qdrant, `mssql/server`.
- Unsure → true: a container whose `image_ref` is empty or an image ID only, or a Compose service
  named `db`, `database`, `postgres`, `mysql`, `mariadb`, `mongo`, `redis`.
- Effective = `has_database_override` if set, else detected. The override survives rediscovery and
  is cleared only by the user ("reset to automatic").

### Definitions

- Bundle (canonical JSON, keys sorted): `{"format": 1, "compose": {working_dir, config_files,
  environment_file, environment_files, missing_files, files: [{path, role, content_b64}]}, "portainer": {...}, "docker":
  <description>}`. Only this is encrypted and fed to the HMAC. `source`, `drift`,
  `compose_version`, mtimes and read time are columns/flags outside it, so an agent upgrade or a
  `touch` (K2) never creates a version.
- A failed or partial read (helper error, Portainer unreachable) creates no version for the part it
  could not read: the new bundle reuses that part from the latest version and the stack gets the
  matching flag. A version without a files part appears only when the files are really `missing`.
- Source rule: Portainer-matched and reachable → `portainer`; else files read and drift `NONE` →
  `compose_files`; else `docker` (specification: moved or modified → flag and fall back to Docker).
  Whatever is found is saved in the bundle in every case.
- Portainer part: `GET /api/stacks/{id}/file` → `StackFileContent` (C5; K10: also for git
  stacks); `Env`, `EntryPoint`, `Type`, `AdditionalFiles` names, `GitConfig` from the stack record
  (K3). `GitConfig` keeps `URL` without user-info, `ReferenceName`, `ConfigFilePath`, `ConfigHash`,
  `TLSSkipVerify`; `Authentication` is dropped and user-info is cut from `URL` before anything else
  touches them, and only `has_authentication` (`Authentication` set, or the URL had user-info) is
  kept. K10: `Authentication.Password` comes back empty on both versions, but 2.39.9 returns
  credentials written into the repository URL in `GitConfig.URL`; 2.45.5 hides URL credentials
  completely (no user-info, `Authentication` null), so `has_authentication` is false there.
- Masking (one function, used by view and diff): env-style content (`.env`, env files, Portainer
  `Env`, container `Env`) → every value replaced by `«hidden:<8 hex>»` where the tag is an HMAC of
  stack id, name and value (equal values compare equal across versions, nothing is revealed);
  Compose YAML → values under `environment`, values of keys matching
  `(?i)pass|secret|token|key|auth|credential|cert`, and URL user-info; Docker description → `Env`
  values, matching label values, all volume `Options` values (K4), command arguments after a
  matching flag (in any list of strings: `Cmd`, `Entrypoint`, `Healthcheck.Test`, ...). Compose
  `command`/`entrypoint`/`healthcheck` arguments and labels follow the same key/flag rule, in
  block and flow (`[...]`, `{...}`, over several lines too) form alike; URL user-info is the
  password of `user:password@` or a token alone as the user name (`https://<token>@host`); every value under `driver_opts` (volumes and networks: a CIFS `o:` holds the password)
  is hidden. In the Docker description every value of any `Options` or `DriverOpts` object at
  any depth is hidden: volume options, `HostConfig.Mounts[].VolumeOptions.DriverConfig.Options`
  (`docker run --mount type=volume,volume-opt=...`, echoed by the Engine there) and network
  driver options. Portainer `Env` is masked pair by pair (a value may hold newlines). YAML that
  does not parse is masked line by line after the first `:` or `=`.
- Masking is best-effort (a secret under an innocent key stays visible). That is why the masked
  view and diff are admin-only and never reach observers, logs or notifications; the clear view
  adds step-up and audit.
- Diff: unified diff (3 lines of context) of masked texts per file/part between two versions.
- Clear view and download: decrypt, step-up, audit `definition.reveal` / `definition.download`
  with stack and version only.

### Portainer

- Client: `httpx`, header `X-API-Key`, timeout 10 s; `http://` only with `allow_http` (UI
  warning). Responses are never logged. TLS, one of three modes (K11):
  - system CAs with hostname check (a certificate the admin installed from a public CA);
  - `ca_pem` with hostname check (the admin's own CA, Portainer `--sslcert/--sslkey`);
  - `pinned_cert_pem`: Portainer's generated certificate is self-signed with SAN `localhost`
    and `0.0.0.0` only, so it fails the hostname check for any real name. The central fetches the
    presented certificate (`POST /portainer-instances/certificate`), shows its SHA-256
    fingerprint, subject, SAN and expiry, and stores the PEM when the admin confirms (the instance
    change already needs step-up). Every connection uses an SSL context whose only trust anchor is
    that certificate, with the hostname check off (K11: accepted by Python 3.13 / OpenSSL 3.5 with
    `VERIFY_X509_STRICT`; a different certificate is refused in the handshake, before any request
    and so before the key is sent). The error says "certificate changed". The certificate is
    kept across restart and recreate (stored in Portainer's `/data/certs`, valid 5 years), so it
    changes only on renewal or replacement, and then the admin re-confirms.
  - Portainer keeps plain HTTP on 9000 open by default (`GET /api/ssl` → `httpEnabled`, K11);
    the UI recommends 9443.
- Register/test: `GET /api/status` → `Version` (K3 script), `GET /api/endpoints` with the key.
  Supported versions 2.39.x and 2.45.x (K3, K9–K11 on 2.39.9 and 2.45.5); other versions:
  warning only.
- `GET /api/endpoints` (K9): the client reads only `Id`, `Name`, `Type`, `URL`, `Status`
  (1 up, 2 down) and `Agent.Version`; the rest is dropped unread (items carry `EdgeKey` and
  `AzureCredentials`). Only `Type` 1 (Docker API or socket) and 2 (Portainer Agent on Docker) are
  used; 3 (Azure), 4 (Edge on Docker), 5 (local Kubernetes), 6 (Agent on Kubernetes) and 7 (Edge
  on Kubernetes) are listed as "not supported" and never called (K9: types 1, 2, 4, 7 observed,
  all seven from source). Edge and Kubernetes environments are not supported in stage 4.
- Environment matching: every 5 min per instance and on save: `GET /api/endpoints`, then
  `GET /api/endpoints/{id}/docker/info` → `ID` (C5; K9: equals the engine's own ID through the
  Portainer Agent too) compared with `Node.docker_engine_id` (Hello).
  An engine ID present on two nodes or two environments → no match, `duplicate_engine_id` on the
  nodes (cloned hosts; K9: Portainer also accepts two environments on the same agent, and a
  local-socket plus an agent environment on one engine is the same case). Environments whose
  `docker/info` fails are skipped. A node keeps its link while its environment is still listed
  but down or its `docker/info` fails (engine ID unknown, not different), as with an unreachable
  instance; it is unlinked when the environment is gone or reports another engine, and its
  matched stacks then become plain Compose projects and are read again (also when an instance
  is deleted). Triggers (every node connection, instance saved) coalesce into one run after
  1 s.
- Stack matching (K3): `GET /api/stacks?filters={"EndpointID":<id>}`; Compose stacks (`Type` 2);
  a stack matches when `EndpointId` = node endpoint, `Name` = project label (both lower-case, K3),
  and label `working_dir` = `ProjectPath`. A project started by hand with the same name fails the
  third test and stays `compose_files`/`docker`. The rule holds on agent environments and for git
  stacks (K9, K10). Containers created through Portainer's container pages (not stacks) carry no
  Portainer or Compose labels (K9): they are standalone `container` units whose definition is the
  Docker description, like any `docker run` container.
- Unmatched project with `working_dir` like `/data/compose/<n>` and missing files →
  `portainer_hint` ("looks like a Portainer stack; register the instance"); its paths exist only in
  Portainer's volume (K3).
- Portainer unreachable: keep the last Portainer part, `portainer_unreachable` flag, Docker part
  still refreshed.

### Agent installation through Portainer (E3)

1. Admin chooses instance, environment and node name. Refused when the environment's engine ID is
   already an active node.
2. Enrolment token as in stage 3 (15 min, single use), linked to instance and environment; it is
   never returned to the browser.
3. `POST /api/endpoints/{eid}/docker/images/create?fromImage=<repo>&tag=<tag>` with the
   `agent.image` setting (E3). A digest reference is sent as `fromImage=<repo>@sha256:<hex>`
   (K9: works on local and agent environments; `tag=<digest>` also works; an unknown digest
   answers 404, and a registry pull limit 500). Any status other than 200 fails the step with that
   status; on 200 the progress stream is read to the end and an `error` entry fails the step
   (proposed; not seen in K9).
4. `POST /api/endpoints/{eid}/docker/containers/create?name=ferryway-agent` with the values of the
   stage 3 command: env `FERRYWAY_CENTRAL_URL`, `FERRYWAY_ENROLL_TOKEN`, `FERRYWAY_CA_FINGERPRINT`;
   label `io.ferryway.component=agent`; `HostConfig.Binds` socket + `ferryway-agent-state:/state`,
   `RestartPolicy unless-stopped`, `ReadonlyRootfs` (E3 tested these); `CapDrop ["ALL"]`,
   `SecurityOpt ["no-new-privileges"]` (K9: inspect returns every value as sent on local and agent
   environments; inside, `CapEff` 0 and `NoNewPrivs` 1; Portainer adds no labels). One builder
   produces both the `docker run` line and this body; a unit test checks they carry the same
   values.
5. `POST .../containers/{id}/start` (E3). Through Portainer Agent 2.39.x it answers 400 "starting
   container with non-empty request body ..." whatever the client sends (K9, Engine 28 and 29);
   on that 400 the central calls `POST .../containers/{id}/restart?t=0`, which starts a created
   container (K9, every version combination). Docker 409 on create → "an agent container already
   exists". Start failure → the container is removed (`DELETE ...?force=true&v=true`; K9: 204,
   also through the agent).
6. Wait up to 2 min for the token to be used; the node is linked to the environment when its Hello
   engine ID equals the environment's (the matching that runs after each connection). The
   token's environment links nothing by itself: the token is readable in the container's
   environment until used, and a node enrolled with it elsewhere must not inherit the link.
- The token is visible in the container's env through Portainer and `docker inspect` until used,
  as with the pasted command; the agent ignores it once it has a certificate (stage 3).
- Node delete of a Portainer-linked node offers "remove the agent container through Portainer"
  (same `DELETE` calls; K9 on local and agent environments). `v=true` keeps named volumes (K9), so
  the state volume is removed with its own `DELETE .../volumes/ferryway-agent-state` (proposed:
  it holds the revoked certificate and key). Both names are fixed, so nothing is removed while
  another active node has the same engine ID or the same Portainer link (the host was enrolled
  again): `portainer_error = agent_in_use`, and `agent_in_use: true` in the delete answer (also
  without Portainer), where the UI shows no removal command. A create answer that is not JSON
  fails the install (`bad_answer`), removes the container by name and expires the token.

### API (`/api/v1`)

| Method and path | Role | Notes |
| --- | --- | --- |
| `GET /stacks?node_id=&status=` | all | list; no definition content |
| `GET /stacks/{id}` | all | components, flags, database flag; observer: no definition versions |
| `PATCH /stacks/{id}` | admin | `{has_database: true \| false \| null}`; audit |
| `PATCH /stacks/{id}/components/{cid}` | admin | `{included: true \| false \| null}`; 409 when locked or not volume/bind/image |
| `DELETE /stacks/{id}` | admin | `missing` stacks only, typed name |
| `POST /nodes/{id}/inventory` | admin | 202 `{operation_id}` |
| `POST /stacks/{id}/definition/read` | admin | 202 `{operation_id}` |
| `GET /operations/{id}` | all | status of a fast read |
| `GET /stacks/{id}/definitions` | admin | versions: number, source, drift, size, created_at |
| `GET /stacks/{id}/definitions/{v}` | admin | masked view |
| `GET /stacks/{id}/definitions/{v}/diff?against={w}` | admin | masked unified diff |
| `POST /stacks/{id}/definitions/{v}/reveal` | admin, step-up | clear content; audit |
| `POST /stacks/{id}/definitions/{v}/download` | admin, step-up | zip of files + Docker description; audit |
| `GET /portainer-instances` | all | no key |
| `POST /portainer-instances`, `PATCH .../{id}` | admin, step-up | key write-only; a PATCH that changes the URL, `allow_http` or the trusted certificate/CA needs the key again (422 `api_key_required`: the stored key is sent only to the server it was confirmed for) |
| `DELETE /portainer-instances/{id}` | admin, step-up | typed name; unlinks nodes and stacks |
| `POST /portainer-instances/{id}/test` | admin | version, environment count |
| `POST /portainer-instances/certificate` | admin | `{url}` → fingerprint (SHA-256), subject, SAN, expiry, PEM of the presented certificate; nothing stored, no key sent |
| `GET /portainer-instances/{id}/environments` | admin | id, name, engine ID, linked node |
| `POST /nodes/enrollment/portainer` | admin, step-up | `{name, instance_id, endpoint_id}` → `{node_pending, expires_at}` |

Step-up on Portainer instance changes: owner decision of 10 Dec (open question 15; the key
controls every environment). New audit actions: `inventory.request`,
`definition.read_request`, `definition.reveal`, `definition.download`, `stack.update`,
`stack.component.update`, `stack.delete`, `portainer.create|update|delete|test`,
`node.enroll_portainer`, `node.agent_remove_portainer`. `detail` never holds content, keys or
values.

## Web UI

- **Stacks** (`/stacks`, grouped by node, node filter): name, kind (Compose, Portainer, single
  container), containers running/total, health, definition state (text + icon: ok, newer, moved,
  unknown), "database" badge, missing badge, last seen. Polling 5 s.
- **Stack detail** (`/stacks/:id`): components tab (containers with state, health, restart policy,
  one-off greyed; volumes with include switch, network volumes locked with reason; binds with
  include switch, system paths locked with reason; networks; images with origin hint); definition
  tab (admin only: source, drift explanation, versions list, diff between two versions, "read now",
  "show in clear" and "download" behind the step-up dialog, cleared when leaving the tab); settings
  tab (database flag with detected value and "reset to automatic").
- **Settings → Portainer**: list, add/edit (URL, key write-only, certificate: "trust this
  certificate" with the fetched SHA-256 fingerprint, or CA PEM; HTTP opt-in with warning), test,
  environments with type, linked node or duplicate-ID warning; unsupported types greyed.
- **Nodes → Add node**: the Portainer option is enabled: instance → environment (only unlinked
  environments of `Type` 1 or 2 with `Status` up) → name → install, progress until the node
  connects.
- Node page: "inventory stale", unattached volumes/networks, `duplicate_engine_id` warning
  (the nodes list: an "Inventory details" section per node, from `GET /nodes/{id}`: unattached
  volumes and networks, excluded Ferryway containers, inventory warning codes with en and it
  texts).
- en + it for every string.

## Tests

- Go unit: label parsing (K1 cases: `--env-file`, `--project-directory`, scale, one-off,
  `depends_on` order), grouping, Ferryway exclusion (label and hostname), system paths (each entry,
  `/var/run` alias, siblings such as `/process` not matched), volume kinds and option stripping
  (CIFS fixture with an invented password never in the message), image origin with and without
  `Identity`, chunking at the 3 MiB boundary, Docker description normalisation (restart and
  recreate with the same config → identical bytes), drift decision table.
- Go integration (real Docker; every resource under a test-only name prefix, removed at the end):
  D1–D5 as tests on the agent image; `.env` mode 0600 owned by another uid readable by the helper
  (K12, K13); `--env-file` project (K13), with two flags; a service added and not started →
  `NEWER`, profile-gated and scale-0 services ignored; missing working dir → `MOVED` and no
  directory created on the host; the helper's seccomp profile; standalone recreate. Run by
  `./dev go-it` in a throwaway `docker:28.0.4-dind` engine (K8), never on the host engine.
- Python: inventory upsert (new, unchanged, missing, renamed single container), overrides survive
  rediscovery, locked components refuse overrides, database detection table, version created only
  on HMAC change, masking (planted values absent from view and diff), reveal needs step-up and is
  audited, observer gets 403 on every definition endpoint, Portainer client against a fake server
  (K3 field sets of both versions, 409 on create, unreachable), matching (K3 three-part rule,
  duplicate engine ID), install builder equivalence with the stage 3 command, environment `Type`
  filter (K9), start 400 → restart fallback (K9), `GitConfig.URL` user-info and
  `Authentication` stripped (K10), pinned certificate (same certificate accepted; a changed one
  refused before any request; K11), drift row 4 (K8). SQLite and PostgreSQL.
- Leak test (extends stage 2/3): planted invented secrets in `.env`, an `env_file`, an inline
  `environment` value and a `--password=` command argument in the Compose file, Portainer `Env`
  and CIFS volume options must not appear in the masked view or diff, nor in central logs, agent
  logs, audit, alerts, API responses (except reveal and download) or, in clear, in the SQLite
  file bytes.
- E2E (`./dev e2e`): Portainer CE 2.45.5 and 2.39.9 (pinned) on the test host, admin through the
  setup token (C5), API key; register the instance; add the node through Portainer; node connects
  and is linked to the environment; deploy one Portainer stack, one Compose project from files and
  one single container; inventory groups them, excludes the agent and system binds; definitions
  read (Portainer source, files source, Docker source); change `.env` → `NEWER`; move the project
  directory → `MOVED`; reveal requires step-up; observer sees stacks but no definitions; node delete
  removes the agent container through Portainer. Clean up everything the test created.
  The node is added through an agent-type environment: Portainer Agent of the same pinned
  version in privileged `docker:28.0.4-dind` (K9 setup), so install, engine-ID matching, the
  2.39.x start fallback and Engine 28 are covered; the local-socket environment (test host
  engine) is a different engine, never the same one (same engine → `duplicate_engine_id`, K9).
  To settle when the e2e is written: how `agent.image` (a local build) reaches the dind node,
  which K9 did with `docker save | docker load` while install step 3 pulls, and how the node
  reaches the central's agent port.
  Settled as built (`tests/e2e/README.md`): no agent runs on the test host's engine (it would
  inventory other projects' containers); the stage 3 agents, the fixtures and Portainer CE
  (local-socket environment = that engine, matched to the stage 3 node) run in one
  `docker:28.0.4-dind` engine, the Portainer Agent and the installed agent in a second one. The
  agent image is copied in with `docker save | docker load` and pushed to a registry inside the
  second engine (`localhost:5000`; loopback registries need no TLS, `dockerd` reference
  "Insecure registries"), so install step 3 really pulls; `nodes.agent_image` is set through
  the settings API. The engines reach the agent port through the test network; their
  default-bridge containers resolve its name through the engine daemon's `--dns` (a UDP relay
  in the test runner): default-bridge containers get a copy of the engine's `resolv.conf`
  (Docker docs, DNS services), and with only the loopback embedded DNS there Docker fell back
  to `8.8.8.8` (observed, Engine 28.0.4). With `--dns` set, the embedded DNS of an inner
  user-defined network did not resolve single-label names (observed), so the engines carry
  dotted aliases. Portainer 2.45.5 by default; `FW_PORTAINER_VERSION=2.39` (2.39.9) runs the
  same checks on the other supported line, `FW_E2E_PART=portainer` only the Portainer parts.
  Acceptance tests closed: P1 (Portainer part, local-socket and agent environments).

## Drafting checks (Engine 29.10, busybox 1.37; commands run by hand, not kept as scripts)

- **D1.** Project with a relative bind, an `env_file` and a `.env` interpolation, deployed by host
  Compose 5.8.0. `docker compose -p <p> --project-directory <dir> -f <dir>/compose.yaml config
  --hash '*'` in `docker:29.10.0-cli` (Compose 5.7.1), run from `/`, `--network none`, no Docker
  socket, `<dir>` bind-mounted read-only at the same path: hashes equal both services' labels.
- **D2.** Same, `<dir>` mounted at another path: the service with the relative bind gets a different
  hash; the other is unchanged.
- **D3.** `config --format json --no-interpolate` keeps `env_file` as `[{path (absolute),
  required}]`; without `--no-interpolate` the key is absent and the values are merged into
  `environment`.
- **D4.** `--log-driver none`: output reaches an attached client; `docker logs` answers
  "configured logging driver does not support reading".
- **D5.** Default container hostname = first 12 hex characters of the container ID.

## Open questions

1. Resolved (K9): agent-type environments (Portainer Agent 2.45.5 and 2.39.9 on Engine 28.0.4 and
   29.10.0) pass the Docker proxy with the same key sets (volume list adds `ResourceID`) and an
   identical container inspect, `docker/info` `ID` is the node engine's, and the
   install body works; agent 2.39.x refuses `start` (restart fallback, install step 5). The e2e
   adds the node through an agent environment.
2. Resolved (K9): `Type` 1–7 recorded (only 1 and 2 used) and the `GET /api/endpoints` fields of
   both versions listed in the REPORT; the client reads six of them.
3. Resolved (K10): `Authentication.Password` is returned empty; 2.39.9 returns credentials
   written into the repository URL, so user-info is cut from `GitConfig.URL` (Portainer part).
4. Reading `AdditionalFiles` content is untested; stage 4 saves names only, with a warning.
5. Resolved (K11): the generated certificate has SAN `localhost`/`0.0.0.0` only; the central pins
   it as the only trust anchor with the hostname check off (`pinned_cert_pem`, fingerprint shown
   for confirmation) or uses the admin's own CA (`ca_pem`).
6. Resolved (K9): `CapDrop`, `SecurityOpt`, `ReadonlyRootfs`, binds and restart policy round-trip
   through both proxies, removal works, pull by digest works (`fromImage=<repo>@sha256:...`).
7. Hash portability across Compose versions and the first correct version after 5.0.1 (K2, REPORT
   open question 3). K8: a Compose 2.35.0 deployment is partly not reproduced by 5.8.0 (drift
   row 4); other 2.x versions untested.
8. "Built locally" without `Identity`: real `docker build` untested (K5, REPORT open question 1);
   the classic store (Engine 28, K8) has no `Identity`, and its `Id` differs from `RepoDigests`.
9. Resolved (K8): a real Engine 28.0.4 serves every inventory call at 1.48 to the agent's client
   module; differences are listed under "Inventory collection". Engine 28.0 stays the minimum.
10. NFS/CIFS behaviour at container start (K4, REPORT open question 5): matters from stage 6.
11. Resolved (K12): `CapDrop ALL` + `DAC_READ_SEARCH` reads files and directories of any owner on
    a read-only mount and cannot write; without it the helper cannot read a 0600 file of another
    uid.
12. Resolved (K13): the Compose 5.8.0 binary runs standalone in a scratch image (no CLI, `HOME`,
    config dir or `DOCKER_HOST` needed), with the socket and under the helper profile; the agent
    image ships only it (read definition step 6). The static CLI would cost another 33 MiB.
13. Compose `include:` / `extends:` files and env files outside `working_dir` are not saved (only
    reported).
14. Duplicate engine IDs: no manual link in stage 4; does the owner want one?
15. Owner decisions taken on 10 Dec (resolved):
    - Drift ("definition newer than containers") is detected with the Compose config hash (K2),
      not with file modification times.
    - Include/exclude applies to volumes, bind folders and images, all included by default. The
      definition is always saved. Containers and networks are listed without a choice (they are
      part of the definition). Excluded images matter from phase 2 (copy of local images).
    - Adding or changing a Portainer instance requires step-up.
    - Standalone containers (started with `docker run`, no Compose labels) are first-class backup
      units: each one is its own "stack" of kind `container`, with its own schedules, retention
      and history; its definition is the Docker description; volumes, binds and image have the
      same include/exclude choice; restore recreates it from that description. The UI labels
      these units "Container" instead of "Compose project" / "Portainer stack".
    Still technical, no owner input needed: the database image list and the "unsure → true" rule
    (specification), observers see drift flags but never definition versions.
16. ~~The containerd data directory on the fixed list?~~ Settled by the owner (11 Dec): it is not
    a system folder; binds on it or under it are not locked and are copied like any other (the
    helper still never mounts it).
18. Containers started with `docker run --rm` (temporary jobs) and Swarm tasks become standalone
    units like any container, and stay as `missing` stacks after they end. Owner: list them,
    flag them, or leave them out?
17. `Operation` is introduced here in minimal form; check against the stage plan for backup.
