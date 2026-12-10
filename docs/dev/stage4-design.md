# Stage 4 design – inventory, definitions, Portainer

Contract for stage 4. Behaviour source: specification sections "Agente" (scoperta degli stack,
cartelle in bind, operazioni fisse), "Definizioni degli stack", "Backup" (riconoscere i database),
"Installazione e configurazione" (aggiungere un nodo con Portainer), "Centrale" (ruoli, azioni con
2FA ripetuta), "Sicurezza". Message schema: `proto/ferryway/agent/v1/channel.proto` (only additions,
listed below). Evidence: `spikes/stage4/REPORT.md` (K1–K7, scripts and logs in `spikes/stage4/`),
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
  API version (stage 3); support from 1.48 (Engine 28.0, K7). Parsers treat missing keys as empty
  (K7: at 1.57 empty image `Config` fields are omitted; at 1.48 `Identity` is missing).
- Grouping (specification, "scoperta degli stack"): containers with `com.docker.compose.project`
  form one `COMPOSE_PROJECT` stack per project; every other container is a `SINGLE_CONTAINER`
  stack keyed by name. A `docker run` container has no Compose labels (K1).
- One-off containers (`com.docker.compose.oneoff=True`, K1) are reported in their project with
  `oneoff`; the central lists them but never counts them for stop/start or health.
- `depends_on` is parsed from `service:condition:restart` entries and sorted (K1: order unstable;
  `required: false` is not recorded, so it is not available).
- `config_files` is split on `,` (K1). A path containing a comma is reported as a warning and the
  stack's definition read falls back to Docker only.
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
the central only for display.

### Read definition

1. Resolve `stack_key` against live containers (names must belong to the inventory; unknown key →
   `REJECT_REASON_INVALID`). Labels come from the most recently created non-one-off container; if
   containers disagree on `working_dir`, set `working_dir_mixed` (K2: after a move and `up`, only
   recreated containers carry the new labels).
2. Build the Docker description (below) for every container of the stack and the volumes and
   networks they use. Always, whatever `read_compose_files` says.
3. If `read_compose_files` and the stack is a Compose project, run the helper in a service
   container:
   - image: the agent's own image ID; `--network none`; no Docker socket; read-only rootfs;
     `CapDrop ALL` + `CapAdd DAC_READ_SEARCH` (read files of other owners; open question 11);
     `no-new-privileges`; tmpfs `/tmp`; label `io.ferryway.component=service`; name
     `ferryway-svc-<first 8 of operation id>`.
   - mounts: `working_dir`, and the directory of every `config_files` entry and of the
     `environment_file` label outside it, each with `Type: bind`, read-only, at the **same
     absolute path** (D2: another path changes the hash of services with relative binds). `--mount`
     style (`HostConfig.Mounts`) so a missing host path fails instead of being created (K4: `-v`
     creates a missing path as a directory). A missing directory → those files are `missing`.
   - `HostConfig.LogConfig.Type = none`; the agent attaches to stdin/stdout before start, sends the
     request as one JSON line on stdin, reads one JSON document on stdout (D4: output reaches the
     attached stream and is not kept by the log driver). Removed after reading; 60 s timeout.
4. Helper steps (inside the service container):
   - read every `config_files` entry, `<working_dir>/.env` when present (K1: the default `.env`
     leaves no label), and the `environment_file` label file; only regular files; size limits above.
   - `docker compose -p <project> --project-directory <working_dir> -f <each config file>
     [--env-file <label>] config --hash '*'`, run from `/`; output lines `<service> <hash>`
     (D1: works without socket and network, on a read-only mount, with Compose 5.7.1 inside
     `docker:29.10.0-cli`; the `--env-file` variant is untested, K2 "proposed recipe"; the agent
     integration tests repeat D1 with the pinned Compose and with `--env-file`).
   - `... config --format json --no-interpolate` → `services.*.env_file[].path` (absolute, D3); the
     files under `working_dir` are read as `SERVICE_ENV_FILE`; others are listed in `warnings`
     (specification: env files are saved when inside the working directory).
   - build-only services (`build:` without a usable pulled image) are reported in `warnings` as
     "built locally"; build contexts are never read.
5. Drift (K2), per stack; the first matching row wins:

   | # | Condition | Drift |
   | --- | --- | --- |
   | 1 | single container, or `read_compose_files = false` | `NOT_APPLICABLE` |
   | 2 | any `config_files` entry missing (K2: enough to detect a move) | `MOVED` |
   | 3 | helper failed, or any service without `current_hash` or with empty `deployed_compose_version` | `UNKNOWN` |
   | 4 | some service has `current_hash != label_hash` | `NEWER` |
   | 5 | otherwise | `NONE` |

   - A `NEWER` where the deployed version differs from the helper's version carries warning
     `compose_version_differs` (K2: hashes across distant Compose versions are not proven).
   - mtime is never used (K2: false positives on `touch`, comments, and after partial recreation).
     This replaces the specification's "file modified after the containers were created" test with
     "files differ from what the containers run"; owner to confirm (open question 15).
6. Compose in the agent image: pinned **5.8.0** (K2: 5.0.1 computes wrong hashes for services
   with `env_file`; 5.7.1 and 5.8.0 correct). How the plugin is invoked without the Docker CLI is
   open question 12.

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
  kind (`compose` | `single`), name, status (`present` | `missing`), first_seen_at, last_seen_at,
  portainer_instance_id, portainer_stack_id (nullable), definition_source (`portainer` |
  `compose_files` | `docker`), definition_drift, definition_flags (JSON: `working_dir_mixed`,
  `portainer_unreachable`, `portainer_hint`, warnings codes), definition_read_at,
  has_database_detected (bool), has_database_override (nullable bool), max_downtime_minutes (30),
  health_timeout_minutes (5), deleted_at.
- `Component`: id, stack_id, kind (`container` | `volume` | `bind` | `network` | `image`), key
  (container name, volume name, cleaned host path, network name, image reference or ID; unique with
  stack_id and kind), docker_id, summary (JSON from the inventory), present, first_seen_at,
  last_seen_at, included_override (nullable bool), locked_reason (`system_path` | `network_volume`
  | `ferryway`, nullable). Effective `included` = locked → false; else override; else true
  (specification: binds included by default, decided 10 Dec). Phase 1 accepts an override only for
  `volume` and `bind`; the others are informational.
- `DefinitionVersion`: id, stack_id, version (int, from 1, unique with stack_id), source,
  content (encrypted, AAD as stage 2), content_hmac (HMAC-SHA256 with HKDF label
  `ferryway/v1/definition-hmac`, hex), size_bytes, drift, compose_version, operation_id,
  created_at. A row is written only when `content_hmac` differs from the stack's latest version.
- `PortainerInstance`: id, name (unique), url, api_key (encrypted), ca_pem (nullable, accepts a
  self-signed certificate), allow_http (bool, default false), version, last_ok_at, last_error,
  created_at.
- `Node` uses the stage 3 columns `portainer_instance_id`, `portainer_endpoint_id`, plus
  `portainer_match` (`matched` | `none` | `duplicate_engine_id`).
- `EnrollmentToken` gets `portainer_instance_id`, `portainer_endpoint_id` (nullable).

### Inventory processing

- Validate every chunk (counts ≤ 5000 per list, strings ≤ 4096 bytes), assemble, then one
  transaction: upsert stacks and components by key, mark absent ones `missing` (never deleted
  automatically), store `NodeInventory`.
- Volumes and networks are attached to a stack through container mounts and network names; a
  volume or network with a Compose project label whose project has no container stays unattached
  (shown on the node page).
- Excluded components: binds with `system_path` → `locked_reason=system_path`; NFS/CIFS/plugin
  volumes → `network_volume` (specification: not copied, recreated from the definition).
- Definition reads are scheduled for a stack when it is new, when the set of `(service,
  config_hash)` (Compose) or container ID (single) changed since the last read, when the user asks,
  and every 24 h. At most one pending read per stack.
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
  environment_file, files: [{path, role, content_b64}]}, "portainer": {...}, "docker":
  <description>}`. Only this is encrypted and fed to the HMAC. `source`, `drift`,
  `compose_version`, mtimes and read time are columns/flags outside it, so an agent upgrade or a
  `touch` (K2) never creates a version.
- A failed or partial read (helper error, Portainer unreachable) creates no version for the part it
  could not read: the new bundle reuses that part from the latest version and the stack gets the
  matching flag. A version without a files part appears only when the files are really `missing`.
- Source rule: Portainer-matched and reachable → `portainer`; else files read and drift `NONE` →
  `compose_files`; else `docker` (specification: moved or modified → flag and fall back to Docker).
  Whatever is found is saved in the bundle in every case.
- Portainer part: `GET /api/stacks/{id}/file` → `StackFileContent` (C5); `Env`, `EntryPoint`,
  `Type`, `AdditionalFiles` names, `GitConfig` from the stack record (K3). `GitConfig` keeps `URL`,
  `ReferenceName`, `ConfigFilePath`, `ConfigHash`, `TLSSkipVerify`; `Authentication` is dropped
  before anything else touches it and only `has_authentication` is kept (K3: field from source,
  redaction unknown).
- Masking (one function, used by view and diff): env-style content (`.env`, env files, Portainer
  `Env`, container `Env`) → every value replaced by `«hidden:<8 hex>»` where the tag is an HMAC of
  stack id, name and value (equal values compare equal across versions, nothing is revealed);
  Compose YAML → values under `environment`, values of keys matching
  `(?i)pass|secret|token|key|auth|credential|cert`, and URL user-info; Docker description → `Env`
  values, matching label values, all volume `Options` values (K4), command arguments after a
  matching flag. Compose `command`/`entrypoint` arguments and labels follow the same key/flag
  rule. YAML that does not parse is masked line by line after the first `:` or `=`.
- Masking is best-effort (a secret under an innocent key stays visible). That is why the masked
  view and diff are admin-only and never reach observers, logs or notifications; the clear view
  adds step-up and audit.
- Diff: unified diff (3 lines of context) of masked texts per file/part between two versions.
- Clear view and download: decrypt, step-up, audit `definition.reveal` / `definition.download`
  with stack and version only.

### Portainer

- Client: `httpx`, header `X-API-Key`, timeout 10 s, TLS verified against system CAs or
  `ca_pem`; `http://` only with `allow_http` (UI warning). Responses are never logged.
- Register/test: `GET /api/status` → `Version` (K3 script), `GET /api/endpoints` with the key.
  Supported versions 2.39.x and 2.45.x (K3 on 2.39.9 and 2.45.5); other versions: warning only.
- Environment matching: every 5 min per instance and on save: `GET /api/endpoints`, then
  `GET /api/endpoints/{id}/docker/info` → `ID` (C5) compared with `Node.docker_engine_id` (Hello).
  An engine ID present on two nodes or two environments → no match, `duplicate_engine_id` on the
  nodes (cloned hosts). Environments whose `docker/info` fails are skipped.
- Stack matching (K3): `GET /api/stacks?filters={"EndpointID":<id>}`; Compose stacks (`Type` 2);
  a stack matches when `EndpointId` = node endpoint, `Name` = project label (both lower-case, K3),
  and label `working_dir` = `ProjectPath`. A project started by hand with the same name fails the
  third test and stays `compose_files`/`docker`.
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
   `agent.image` setting (E3).
4. `POST /api/endpoints/{eid}/docker/containers/create?name=ferryway-agent` with the values of the
   stage 3 command: env `FERRYWAY_CENTRAL_URL`, `FERRYWAY_ENROLL_TOKEN`, `FERRYWAY_CA_FINGERPRINT`;
   label `io.ferryway.component=agent`; `HostConfig.Binds` socket + `ferryway-agent-state:/state`,
   `RestartPolicy unless-stopped`, `ReadonlyRootfs` (E3 tested these); `CapDrop ["ALL"]`,
   `SecurityOpt ["no-new-privileges"]` (Engine API fields, not tested through Portainer: open
   question 6). One builder produces both the `docker run` line and this body; a unit test checks
   they carry the same values.
5. `POST .../containers/{id}/start` (E3). Docker 409 on create → "an agent container already
   exists". Start failure → the container is removed (`DELETE ...?force=true&v=true`).
6. Wait up to 2 min for the token to be used; the node is linked to the environment when its Hello
   engine ID equals the environment's.
- The token is visible in the container's env through Portainer and `docker inspect` until used,
  as with the pasted command; the agent ignores it once it has a certificate (stage 3).
- Node delete of a Portainer-linked node offers "remove the agent container through Portainer"
  (same `DELETE` calls; used in E3 only as cleanup).

### API (`/api/v1`)

| Method and path | Role | Notes |
| --- | --- | --- |
| `GET /stacks?node_id=&status=` | all | list; no definition content |
| `GET /stacks/{id}` | all | components, flags, database flag; observer: no definition versions |
| `PATCH /stacks/{id}` | admin | `{has_database: true \| false \| null}`; audit |
| `PATCH /stacks/{id}/components/{cid}` | admin | `{included: true \| false \| null}`; 409 when locked or not volume/bind |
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
| `POST /portainer-instances`, `PATCH .../{id}` | admin, step-up | key write-only |
| `DELETE /portainer-instances/{id}` | admin, step-up | typed name; unlinks nodes and stacks |
| `POST /portainer-instances/{id}/test` | admin | version, environment count |
| `GET /portainer-instances/{id}/environments` | admin | id, name, engine ID, linked node |
| `POST /nodes/enrollment/portainer` | admin, step-up | `{name, instance_id, endpoint_id}` → `{node_pending, expires_at}` |

Step-up on Portainer instance changes is a proposal (the key controls every environment); not in
the specification's step-up list (open question 15). New audit actions: `inventory.request`,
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
- **Settings → Portainer**: list, add/edit (URL, key write-only, CA PEM, HTTP opt-in with warning),
  test, environments with linked node or duplicate-ID warning.
- **Nodes → Add node**: the Portainer option is enabled: instance → environment (only unlinked
  Docker environments) → name → install, progress until the node connects.
- Node page: "inventory stale", unattached volumes/networks, `duplicate_engine_id` warning.
- en + it for every string.

## Tests

- Go unit: label parsing (K1 cases: `--env-file`, `--project-directory`, scale, one-off,
  `depends_on` order), grouping, Ferryway exclusion (label and hostname), system paths (each entry,
  `/var/run` alias, siblings such as `/process` not matched), volume kinds and option stripping
  (CIFS fixture with an invented password never in the message), image origin with and without
  `Identity`, chunking at the 3 MiB boundary, Docker description normalisation (restart and
  recreate with the same config → identical bytes), drift decision table.
- Go integration (real Docker; every resource under a test-only name prefix, removed at the end):
  D1–D5 as tests on the agent image; `.env` mode 0600 owned by another uid readable by the helper; missing working dir
  → `MOVED` and no directory created on the host.
- Python: inventory upsert (new, unchanged, missing, renamed single container), overrides survive
  rediscovery, locked components refuse overrides, database detection table, version created only
  on HMAC change, masking (planted values absent from view and diff), reveal needs step-up and is
  audited, observer gets 403 on every definition endpoint, Portainer client against a fake server
  (K3 field sets of both versions, 409 on create, unreachable), matching (K3 three-part rule,
  duplicate engine ID), install builder equivalence with the stage 3 command. SQLite and
  PostgreSQL.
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
  Acceptance tests closed: P1 (Portainer part; local-socket environment only, see open question 1).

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

1. Portainer **agent-type** environments (the usual remote-node case) were not tested: K3 and E3
   used a local-socket environment. Docker proxy calls, `docker/info` `ID` and install must be
   verified there before P1 holds for remote nodes; candidate e2e: a pinned Portainer Agent
   container added as a second environment.
2. Environment `Type` values (to skip edge and Kubernetes) and the `GET /api/endpoints` fields were
   not recorded by the spikes.
3. Git stacks untested; whether `GET /api/stacks` returns `Authentication.Password` is unknown
   (K3, REPORT open question 4).
4. Reading `AdditionalFiles` content is untested; stage 4 saves names only, with a warning.
5. Portainer over HTTPS with its self-signed certificate was not exercised (spikes used HTTP).
6. `CapDrop`, `SecurityOpt` and container removal through the Portainer Docker proxy (E3 tested
   binds, restart policy, read-only rootfs, start). Pulling `agent.image` by digest is untested.
7. Hash portability across Compose versions and the first correct version after 5.0.1 (K2, REPORT
   open question 3).
8. "Built locally" without `Identity`: classic image store and real `docker build` untested (K5,
   REPORT open question 1).
9. Real Engine 28 daemon not run; inventory at API 1.48 checked only through Engine 29's
   down-converted answers (K7).
10. NFS/CIFS behaviour at container start (K4, REPORT open question 5): matters from stage 6.
11. `DAC_READ_SEARCH` as the only capability of the helper container: untested.
12. The agent image ships the Compose plugin (stage 0 decision); calling it without the Docker CLI
    (standalone `docker-compose` mode) is untested; alternative: ship the static Docker CLI too.
13. Compose `include:` / `extends:` files and env files outside `working_dir` are not saved (only
    reported).
14. Duplicate engine IDs: no manual link in stage 4; does the owner want one?
15. Owner decisions needed: hash-based drift instead of the mtime wording; include/exclude only on
    volumes and binds in phase 1; step-up for Portainer instance changes; the database list and
    the "unsure" rule; observers see drift flags but no versions.
16. The containerd data directory (`/var/lib/containerd`) is not on the specification's fixed list.
17. `Operation` is introduced here in minimal form; check against the stage plan for backup.
