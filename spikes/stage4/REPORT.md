# Stage 4 – external behaviour checks (discovery and definitions)

Date: 2026-12-10. Host: Docker Engine 29.10.0 (API 1.57, minimum 1.40), containerd image store (`driver-type=io.containerd.snapshotter.v1`), x86_64, LXC.
Rerun: `./run-all.sh` (needs Docker and the pinned images; optional `HASH_IMG2=docker:<ver>-cli` adds a second Compose to K2). Logs, with host paths masked, go to `out/`.
All names and values are invented test data. Every Docker object is named `fwprep-*` (K1–K7) or `fw-s4-*` (K8–K13), and only those are removed. No image is built.
K8–K13 (same date) resolve design open questions 1, 2, 3, 5, 6, 9, 11 and 12. K8 and K9 run privileged Docker-in-Docker daemons on a private network; K9–K11 print only key names, equality results and `fw-s4-*` objects (the Portainer proxy also sees this host's other containers).
Each claim is marked **tested** (with its script), **docs** or **source** (with a link), or **proposed**.

## Versions tested

| Tool | Version | How |
| --- | --- | --- |
| Docker Engine | 29.10.0, API 1.57 | host daemon |
| Compose (agent-like) | 5.0.1 | `docker:29.1-cli`, with the socket and the work dir mounted at the same absolute path |
| Compose (comparison) | 5.8.0 (host plugin), 5.7.1 (`docker:29.10.0-cli`) | K1 case 10, K2 |
| Portainer CE | 2.45.5, 2.39.9 | `portainer/portainer-ce` |
| Test containers | busybox 1.37 | `busybox:1.37` |
| Docker Engine (real daemons, K8, K9) | 28.0.4 (API 1.48, classic `overlay2` store), 29.10.0 (API 1.57, containerd store) | `docker:28.0.4-dind`, `docker:29.10.0-dind` |
| Portainer Agent (K9) | 2.45.5, 2.39.9 | `portainer/agent` |
| Compose standalone (K8, K13) | 5.8.0 | `docker/compose-bin:v5.8.0` (scratch image, only `/docker-compose`) |
| Git server (K10) | Gitea 1.27.3 | `gitea/gitea:1.27.3` |
| Python, OpenSSL (K11, the central's runtime) | 3.13.18, OpenSSL 3.5.9 | `python:3.13-slim` |
| Docker client module (K8) | `github.com/moby/moby/client` v0.6.4 (same as `agent/go.mod`) | `golang:1.27-alpine` |

## Results

| # | Check | Script | Result |
| --- | --- | --- | --- |
| K1 | Compose labels for each way of starting a project | `k1-compose-labels.sh` | PASS. The default `.env` leaves no label. `depends_on` order is not stable |
| K2 | Detecting "definition moved" and "definition changed" | `k2-definition-drift.sh` | PASS. The config-hash method works; mtime does not. The hash needs Compose newer than 5.0.1 |
| K3 | Portainer stack containers, matching, `GET /api/stacks` | `k3-portainer.sh 2.45.5`, `k3-portainer.sh 2.39.9` | PASS on both |
| K4 | Local, NFS, CIFS and bind-backed volumes; bind mounts | `k4-volumes-binds.sh` | PASS. The CIFS password is visible in `volume inspect` |
| K5 | Locally made images versus pulled images | `k5-local-images.sh` | PASS. `RepoDigests` is not a signal on the containerd store |
| K6 | Health, restart policy, start order through the API | `k6-health-order.sh` | PASS. The Engine ignores `depends_on` but enforces `network_mode: service:x` |
| K7 | API versions, and Engine 28 as the minimum | `k7-api-versions.sh` | PASS at the API level only. No Engine 28 daemon was run (see K8) |
| K8 | Real Engine 28.0.4 versus 29.10.0: inventory calls at API 1.48, the agent's client module, Compose 5.8.0 | `k8-engine28.sh` | PASS. No `ImageManifestDescriptor` on 28; a network's unset gateway is not reported |
| K9 | Portainer agent environment: proxy, `docker/info` ID, install body, pull by digest, removal, `Type` values | `k9-portainer-agent.sh 2.45.5`, `k9-portainer-agent.sh 2.39.9` | PASS. Agent 2.39.9 refuses `containers/{id}/start` (HTTP 400); `restart` works |
| K10 | Portainer git stacks and repository credentials | `k10-portainer-git.sh 2.45.5`, `k10-portainer-git.sh 2.39.9` | PASS. `RepositoryPassword` is never returned; 2.39.9 returns credentials written into the URL |
| K11 | Portainer over HTTPS with its own certificate | `k11-portainer-https.sh 2.45.5`, `k11-portainer-https.sh 2.39.9` | PASS. Self-signed, SAN `localhost` only: pin the SHA-256 fingerprint |
| K12 | Helper container with `CapDrop ALL` + `DAC_READ_SEARCH` | `k12-helper-caps.sh` | PASS. Reads files of any owner, cannot write |
| K13 | Compose binary without the Docker CLI | `k13-compose-standalone.sh` | PASS. Works standalone, needs no `HOME`, config or `DOCKER_HOST` |

## K1 – Compose labels (tested with Compose 5.0.1; case 1 `app` repeated with 5.8.0: same labels except `image` and `version`)

| Label | Value seen |
| --- | --- |
| `com.docker.compose.project` | The `-p` value, or else the project directory's name. |
| `com.docker.compose.project.working_dir` | Absolute project directory. This is the directory of the first `-f` file, or `--project-directory` when given. It does not depend on the CLI's current directory. |
| `com.docker.compose.project.config_files` | Absolute paths in load order, comma-joined. Relative and absolute `-f` give the same value. An auto-loaded `compose.override.yaml` is listed second. |
| `com.docker.compose.project.environment_file` | Present only with `--env-file`, as an absolute path. Missing for the default `.env`, and when there is no `.env`. |
| `com.docker.compose.service` | Service name. |
| `com.docker.compose.container-number` | 1..n (`--scale worker=2` gives 1 and 2). Missing on one-off containers. |
| `com.docker.compose.oneoff` | `False` for `up`. `True` for `compose run`, which also adds `com.docker.compose.slug` (64 hex). |
| `com.docker.compose.depends_on` | `service:condition:restart`, comma-joined, e.g. `db:service_healthy:true,init:service_completed_successfully:false`. Empty when there are none. The order differs between containers and runs, so sort before comparing. `required: false` is not recorded. |
| `com.docker.compose.config-hash` | Hash of the resolved service config (see K2). It is the same for different `-p` values. |
| `com.docker.compose.image` | Image digest. 5.0.1 writes the index digest; 5.8.0 writes the platform manifest digest (see K5). |
| `com.docker.compose.version` | Compose version. Empty for Portainer stacks (K3). |

- `--project-directory D -f F/compose.yaml`:
  - Labels: `working_dir=D`, `config_files=F/compose.yaml`.
  - The project name comes from `D`. `.env` and the relative `env_file` are read from `D`.
  - Recreating the stack therefore needs both `working_dir` and every `config_files` entry.
- A `docker run` container has no `com.docker.compose.*` labels. `Config.Labels` is `{}` for busybox, or the `--label` values, and it also includes any labels set in the image.

## K2 – definition moved or changed (tested)

After each change, two signals were compared for each service:
- **mtime:** the newest mtime of the compose file, `.env` and `app.env`, compared with the container's `Created`.
- **hash:** the `config-hash` label compared with `docker compose -p <project> config --hash <service>` on the current files.

| Change | mtime says changed | hash says changed (Compose 5.7.1 and 5.8.0) |
| --- | --- | --- |
| none, just deployed | no | no |
| `touch` only | yes (false) | no |
| comment added | yes (false) | no |
| `.env` value used by `app` | yes, both services | `app` only |
| `env_file` content of `app` | yes, both | `app` only |
| `web` command changed | yes, both | `web` only |
| after `up -d`, only `web` recreated | yes for `app` (false) | no |

- **mtime is not usable.** It gave false positives here. It would also miss changes to files restored with their old mtime (reasoning, not tested).
- **The hash method works per service.** It ignores cosmetic edits and covers interpolation and `env_file`.
  - Tested only for stacks deployed by Compose 5.0.1 and checked with 5.7.1 or 5.8.0. The `up` labels from 5.0.1 and 5.8.0 matched for the same files.
  - A stack deployed by a much older Compose (read its `version` label) may hash differently and look "changed".
- **Compose 5.0.1 (`docker:29.1-cli`) gets `config --hash` wrong for services with `env_file`.** The hash never matches the label, and it does not change when the env file changes. 5.7.1 and 5.8.0 are correct.
- **Proposed recipe (not run in this exact form):** `config --hash` with `-p <project label>`, one `-f` per `config_files` entry, `--project-directory <working_dir>`, and `--env-file` only when that label exists.
- **Portainer stacks:** the method does not apply. Their files are not on the host, and their `version` label is empty.
- **Moved directory:**
  - The `config_files` paths no longer exist, which is enough to detect the move.
  - `up -d -p <same>` from the new place recreates only services whose resolved config contains paths (relative binds). The other containers keep the old `working_dir` and `config_files` labels.
  - So one project can carry two `working_dir` values. Discovery should read labels per container and use the most recently created one.

## K3 – Portainer standalone stacks (tested on 2.45.5 and 2.39.9)

- **Container labels:** `project=<stack Name>`, `working_dir=/data/compose/<stack Id>`, `config_files=/data/compose/<Id>/docker-compose.yml`, `version=` (empty), and no `environment_file` label.
- **Env file:** Portainer writes `stack.env` (the stack `Env`) next to the compose file, and the variables reach the container.
- **Where the files live:** these paths exist only inside Portainer's data volume, not on the host.
- **`GET /api/stacks` fields** (compose stack):
  - Both versions: `Id, Name, Type (2=compose), EndpointId, EntryPoint, Env, ProjectPath, Status, CreationDate, CreatedBy, UpdateDate, UpdatedBy, AdditionalFiles, AutoUpdate, GitConfig (null), Option, FromAppTemplate, Namespace, ResourceControl, SwarmId`.
  - 2.45.5 adds `DeploymentStartStatus` and `DeploymentStatus`.
  - `GET /api/stacks/{id}` and `?filters={"EndpointID":<id>}` work on both versions.
- **Names:** stored lower-cased (`fwprep-K3Upper` becomes `fwprep-k3upper`, in the label too). A second stack with the same normalized name on the same environment is refused with 409.
- **External projects:** a Compose project started outside Portainer is not listed in `GET /api/stacks`.
- **Matching (proposed from these results):**
  1. Find the node by its engine ID (stage 0, C5).
  2. Match the stack where `EndpointId` and `Name` equal the project label.
  3. Also require label `working_dir` = `ProjectPath`. This separates a Portainer stack from a same-named project started by hand.
- **Git stacks (source; tested later in K10):**
  - `GitConfig` is a `RepoConfig`: `URL`, `ReferenceName`, `ConfigFilePath`, `Authentication {Username, Password, AuthorizationType, GitCredentialID}` (2.45.5 adds `Provider`), `ConfigHash`, `TLSSkipVerify`.
  - In 2.45.5 the stored field is deprecated: data comes from a `Source` record (`WorkflowID`), and the list handler fills `GitConfig` back in (`fillStackGitConfig`).
  - Sources: https://github.com/portainer/portainer/blob/2.45.5/api/portainer.go, https://github.com/portainer/portainer/blob/2.45.5/api/http/handler/stacks/stack_list.go, https://github.com/portainer/portainer/blob/2.45.5/api/git/types/types.go, https://github.com/portainer/portainer/blob/2.39.9/api/portainer.go, https://github.com/portainer/portainer/blob/2.39.0/api/git/types/types.go

## K4 – volumes and bind mounts (tested)

- **Creation:** NFS and CIFS local volumes are created with no reachable server. They were never mounted here, because a mount could hang.
- **`docker volume inspect` keys:** `CreatedAt, Driver, Labels, Mountpoint, Name, Options, Scope`.
  - A network volume has `Driver=local` with `Options.type` `nfs` or `cifs`.
  - Compose-created volumes carry `com.docker.compose.project`, `.volume`, `.version`, and `.config-hash` (Compose 5.x).
- **Secrets:** CIFS `username=`/`password=` given in `o=` are readable by anyone who can run `volume inspect`. Treat volume `Options` as secret.
- **Bind-backed local volume** (`type=none,o=bind,device=<dir>`): the container's `Mounts.Source` shows the Docker-managed path. The real directory appears only in `Options.device`.
- **Container inspect, top-level `Mounts[]`:** each entry has `Type` (`bind`, `volume`, `tmpfs`), `Source`, `Destination`, `RW`, `Mode` (`ro`, `z` or empty) and `Propagation` (`rprivate` for binds by default, empty for volumes). Volumes add `Name` and `Driver`; an anonymous volume has a 64-hex `Name`.
- **Where the definitions are stored:** `-v` binds and volumes are in `HostConfig.Binds`. `--mount` entries are in `HostConfig.Mounts` (`Type, Source, Target, ReadOnly, BindOptions.Propagation`). The top-level `Mounts` covers both.
- **Missing host path:** `-v` creates it as a directory. `--mount type=bind` refuses it.

## K5 – locally made images (tested with `docker commit` and `docker import`; no `docker build`)

- **Image ID:** on this containerd store, `Id` equals `Descriptor.digest`, which is the top-level index or manifest digest. The API reference describes `Id` as a digest of the image configuration (https://docs.docker.com/reference/api/engine/version/v1.57.yaml). The classic store was not tested.
- **`RepoDigests` is not a local-versus-pulled signal on this store:**
  - Committed and imported images get one entry per local name (`fwprep-k5/commit@sha256:...`), even under a registry-like tag.
  - Retagging a pulled image adds `<newname>@<same digest>`.
- **`Identity`** (API ≥ 1.53):
  - Tested: `null` for commit and import. For the pulled busybox it is `{"Pull":[{"Repository":"docker.io/library/busybox"}]}`, and that survives a retag.
  - Docs: `Pull` also records the repository after a successful push, so `Pull` present does not mean "not made here". `Identity.Build` (BuildKit build reference) is documented as "trusted information verified by the daemon"; it is the candidate signal for "built locally" but is untested here.
  - Sources: https://docs.docker.com/reference/api/engine/version/v1.57.yaml and https://docs.docker.com/reference/api/engine/version-history/
- **Container side:**
  - `.Image` is the index digest, and `.Config.Image` is the name given.
  - `ImageManifestDescriptor` (API ≥ 1.48) is the platform manifest. Compose 5.8.0 writes that digest into its `image` label.

## K6 – health, restart, start order (tested)

- **Health:**
  - No healthcheck: `State.Health` is `null`. A created, not-started container also has no `Health`.
  - With a healthcheck: `Status` (`starting`, `healthy` or `unhealthy`), `FailingStreak`, and `Log[]` (`ExitCode`, `Output`, times). 5 entries were seen after 8 s.
  - The definition is in `Config.Healthcheck`, with durations in ns.
- **Unhealthy containers keep running.** Restart policies did not act on health.
- **Restart policy fields:** `HostConfig.RestartPolicy {Name: no|always|unless-stopped|on-failure, MaximumRetryCount}`, plus `RestartCount` and `State.Restarting`.
- **Start order** (after `compose up --no-start`, then `POST /containers/{id}/start` one by one):
  - `depends_on` is not enforced. `app` started while `db` was only created.
  - `network_mode: service:app` is enforced. It is stored as `container:<id>`, and starting it before `app` returns 409 "cannot join network namespace of a non running container".
  - So the agent must work out the order itself, from the `depends_on` label and `container:` network modes, and wait for `healthy` where the condition requires it.

## K7 – API versions and Engine 28

- **This daemon (tested):** `ApiVersion=1.57`, `MinAPIVersion=1.40`. It accepts 1.40–1.57, answers 400 "too old" for ≤ 1.39, and "too new" for 1.99.
- **Version matrix (docs, https://docs.docker.com/reference/api/engine/#api-version-matrix):**

  | Engine | Max API | Min API |
  | --- | --- | --- |
  | 28.0 | 1.48 | 1.24 |
  | 28.1 | 1.49 | 1.24 |
  | 28.2 | 1.50 | 1.24 |
  | 28.3–28.5 | 1.51 | 1.24 |
  | 29.0–29.1 | 1.52 | 1.44 |
  | 29.2 | 1.53 | 1.44 |
  | 29.3 and later | 1.54 and later | 1.40 |

- **What this means for Engine 28:** `MinAPIVersion` only limits which clients Engine 29 accepts. To support Engine 28, the agent's client must negotiate down to 1.48; per the docs, negotiation picks the highest version both sides support.
- **What changes at API 1.48** (tested via `/v1.48` on this daemon; these are 29's down-converted answers, not Engine 28's own; K8 compares them with a real Engine 28):
  - Image `Identity` is missing.
  - `GraphDriver` appears instead of `Storage`.
  - The old `NetworkSettings.IPAddress`, `Gateway` and similar fields are present.
  - At 1.57, empty image `Config` fields are omitted, so parsers must treat missing keys as empty.
- **Clients pinned to `DOCKER_API_VERSION=1.48` (tested):** `docker` CLI 29.10 and Compose 5.0.1 work.
- **Agent:** its `go.mod` has no Docker client module yet.

## K8 – real Engine 28 as the minimum (tested)

Two real daemons in privileged Docker-in-Docker on a private network, with the same fixtures in each:
- a Compose project from the K2 template, deployed by the bundled Compose (2.35.0 in `docker:28.0.4-dind`, 5.7.1 in `docker:29.10.0-dind`);
- the same template deployed by the standalone Compose 5.8.0;
- a standalone `docker run` container with a named volume, a read-only bind, a healthcheck, a restart policy, a published port and a user network (`192.0.2.0/24`, RFC 5737).

- **Daemons:**
  - 28.0.4: `ApiVersion=1.48`, `MinAPIVersion=1.24`. `Driver=overlay2` with no `driver-type` entry in `DriverStatus`, so the classic image store.
  - 29.10.0: 1.57 / 1.40, containerd store (`DriverStatus` has `driver-type=io.containerd.snapshotter.v1`).
- **The agent's client module** (`moby/client` v0.6.4, a small program in `k8client/`):
  - It negotiates 1.48 with Engine 28 and 1.57 with Engine 29.
  - It decodes container list and inspect, volume list and inspect, network list and inspect, image list and inspect, and info, into the typed structs.
  - The module's own floor is `MinAPIVersion = "1.40"` (source: `client.go` of v0.6.4 in the module cache, https://pkg.go.dev/github.com/moby/moby/client@v0.6.4#pkg-constants).
  - Docker CLI 29.10.0 also negotiates 1.48 against 28.0.4.
- **Fields the inventory needs** (`k8_inventory.py`, list `NEEDED`) are present on 28 at 1.48, on 29 at 1.48 and on 29 at 1.57.
  - This covers the standalone container: `Config`, `HostConfig.RestartPolicy`, `HostConfig.PortBindings`, `Mounts[]`, `NetworkSettings.Networks.<name>.{IPAMConfig,Aliases,DriverOpts}`, and `State.Health`.
  - So a `docker run` container's Docker description is complete on Engine 28.
- **Differences (28 at 1.48 versus 29 at 1.48):**
  - `ImageManifestDescriptor` (container list and inspect) and image `Descriptor` exist only on 29, even at 1.48. Engine 28.0 (classic store) does not return them, so K5's "API ≥ 1.48" depends on the engine and its store.
  - Image `Identity` is missing on 28. It is missing on 29 at 1.48 too (as K7).
  - Image `Id`:
    - On 28 (classic store) it differs from the digest in `RepoDigests`. The API reference describes `Id` as the digest of the image configuration (K5 source).
    - On 29 (containerd) it equals the `RepoDigests` digest.
    - So image IDs are not comparable across nodes; repository digests are.
  - `GraphDriver` is returned on 28, and on 29 at 1.48. `Storage` is returned on 29 at 1.57. Both are dropped from the Docker description.
  - Engine 28 still returns the legacy `NetworkSettings.IPAddress`, `Gateway`, `MacAddress` and similar fields. Engine 29.10 omits them at 1.48 for running containers. K7 saw them on a created, never-started container. The design does not use them.
  - A network created with `--subnet` and no `--gateway`:
    - 28 reports `IPAM.Config=[{Subnet}]` with no `Gateway`.
    - 29 reports `Gateway=192.0.2.1`.
    - So `IpamPool.gateway` can be empty, and recreation must not invent one.
  - Binds of the project deployed by Compose 2.35.0 are in `HostConfig.Mounts` (with `BindOptions.CreateMountpoint`). The Compose 5.x projects carry them in `HostConfig.Binds` (see the counts in the log). The description keeps both (as K4).
- **Compose 5.8.0 against Engine 28:**
  - `up` works. `config --hash` equals the label it wrote.
  - For the project deployed by the bundled Compose 2.35.0:
    - 5.8.0 reproduces the hash of `app` (`env_file`, `.env` interpolation).
    - It does not reproduce the hash of `web` (relative bind).
  - Against Compose 5.7.1 deployments both hashes match.
  - So a stack deployed by Compose 2.x can look "changed" when nothing changed (K2 open question 3, now seen for 2.35.0).

## K9 – Portainer agent environment (tested on 2.45.5 and 2.39.9)

**Setup.**
- The remote node is Engine 28.0.4 in Docker-in-Docker. It runs `portainer/agent` of the same version, started with the command Portainer's UI generates for standalone Linux (socket and `/var/lib/docker/volumes` mounted, port 9001, `--restart=always`), without its `-v /:/host` mount, which the proxy does not use. Source: https://github.com/portainer/portainer/blob/2.45.5/app/react/portainer/environments/wizard/EnvironmentsCreationView/WizardDocker/AgentTab/DeploymentScripts.tsx. The docs site answered 403 to automated fetches.
- Portainer CE runs on this host. It has a local-socket environment and an agent environment created with `POST /api/endpoints`: `EndpointCreationType=2`, `URL=tcp://<node>:9001`, `TLS`, `TLSSkipVerify` and `TLSSkipClientVerify` all `true`. The source requires those three flags for an agent environment (`endpoint_create.go`).
- Also run:
  - Engine 29.10.0 as the node (`k9-portainer-agent.sh 2.39.9 docker:29.10.0-dind`);
  - mixed versions: server 2.45.5 with agent 2.39.9, and server 2.39.9 with agent 2.45.5 (third argument).
  - The logs of these three extra runs (`out/k9-portainer-agent-2.39.9-engine29.log`, `out/k9-portainer-agent-*-agent-*.log`) come from an earlier revision of the script: the same checks, but without the `fw-s4-k9-net` network fixture.

**Environment types** (source: https://github.com/portainer/portainer/blob/2.45.5/api/portainer.go and the 2.39.9 tag, same order in both):

| `Type` | Meaning | Seen here |
| --- | --- | --- |
| 1 | Docker, local socket or Docker API | yes (local) |
| 2 | Portainer Agent on Docker | yes (agent) |
| 3 | Azure ACI | source only |
| 4 | Edge Agent on Docker | yes: edge created with `ContainerEngine=docker`, no agent connected |
| 5 | Kubernetes, local | source only |
| 6 | Portainer Agent on Kubernetes (an agent environment whose agent reports Kubernetes) | source only |
| 7 | Edge Agent on Kubernetes | yes: edge created without `ContainerEngine`, no agent connected |

- `EndpointCreationType` is a different enum: 1 local Docker, 2 agent, 3 Azure, 4 edge, 5 local Kubernetes (source: `api/http/handler/endpoints/endpoint_create.go` at both tags).
- `Status` is 1 when the environment is up and 2 when it is down (`EndpointStatusUp`/`Down`, `portainer.go`).

**`GET /api/endpoints` item keys** (`out/k9-<version>-endpoint-keys.txt`):
- Both versions return: `Agent{Version}`, `AzureCredentials`, `ComposeSyntaxMaxVersion`, `ContainerEngine`, `Edge`, `EdgeCheckinInterval`, `EdgeID`, `EdgeKey`, `GroupId`, `Heartbeat`, `Id`, `Kubernetes`, `LastCheckInDate`, `Name`, `PostInitMigrations`, `PublicURL`, `SecuritySettings`, `Snapshots`, `Status`, `TLSConfig`, `Type`, `URL`, `UserTrusted`.
- 2.39.9 adds `AuthorizedTeams`, `AuthorizedUsers`, `Gpus`, `TagIds`, `Tags`, `TeamAccessPolicies` and `UserAccessPolicies`.
- `EdgeKey` is set on edge environments and `AzureCredentials` exists, so this response holds secrets and is never logged.
- `Agent.Version` is the agent's version on agent environments.

**Docker proxy on the agent environment:**
- `docker/info` `ID` equals the node engine's own `ID` (local environment: this host's ID). This holds on both versions and on both node engines.
- `docker/version` reports the node's engine (28.0.4 / 1.48).
- A versioned path (`/api/endpoints/{id}/docker/v1.48/version`) works through both proxies.
- For the `fw-s4-*` objects, the lists (containers, networks, images, volumes) through the agent have the same key sets as the engine's own answers; only the volume list adds a key, `ResourceID`. Container inspect was compared by value and is byte-identical (sorted JSON).
- A second environment on the same agent URL is accepted (HTTP 200) and reports the same `ID`. So the design's `duplicate_engine_id` case happens without any cloning. A local-socket and an agent environment on the same engine would do the same.

**Install body:**
- Create works on the local and the agent environment. The body was: socket bind plus named volume, `RestartPolicy unless-stopped`, `ReadonlyRootfs`, `CapDrop ["ALL"]`, `SecurityOpt ["no-new-privileges"]`, label `io.ferryway.component=agent`, and invented `FERRYWAY_*` env.
- Inspect returns these values exactly as sent. Inside the container: `CapEff 0000000000000000`, `NoNewPrivs 1`.
- Portainer adds no labels.
- A second create with the same name gets 409.

**Start:**
- `POST .../containers/{id}/start` with no body:
  - 204 through agent 2.45.5 and on local environments.
  - **HTTP 400** through **agent 2.39.9**, whatever the server version and the node engine (28 and 29): "starting container with non-empty request body was deprecated since API v1.22 and removed in v1.24".
- Sending `Content-Length: 0` does not help.
- `POST .../containers/{id}/restart?t=0` on the created container starts it (204) in every combination where `start` failed: agent 2.39.9 with server 2.39.9 or 2.45.5, on Engine 28 and 29.

**Pull by digest** (`busybox@sha256:<1.36.1 index digest>`, an image on neither engine before):
- Both `fromImage=<repo>@<digest>` and `fromImage=<repo>&tag=<digest>` work on both environments.
- A digest that does not exist answers HTTP 404, not a 200 stream.
- While Docker Hub's anonymous pull limit was exhausted (one `run-all.sh` pass on this host), the same pulls answered HTTP 500 through both proxies. So the install step must report the HTTP error, not only stream errors.
- `DELETE /images/<repo>@<digest>` removes it.

**Removal:**
- `DELETE .../containers/{id}?force=true&v=true` removes the running container (204, then inspect 404).
- The named state volume is kept, because `v` removes anonymous volumes only. It needs its own `DELETE /volumes/{name}` (204).

**Portainer stack on the agent environment:**
- Labels: `working_dir=ProjectPath=/data/compose/<Id>`, empty `version`.
- The compose file exists in Portainer's data volume, not on the node.
- The K3 three-part match holds.
- Deleting the stack through Portainer removes its containers from the node.

## K10 – Portainer git stacks (tested on 2.45.5 and 2.39.9)

A private repository on Gitea 1.27.3 on the private network (anonymous clone refused, 401), deployed with `POST /api/stacks/create/standalone/repository`.

- **Credentials in `RepositoryUsername` / `RepositoryPassword`:**
  - The password is in no answer: not in the create response, `GET /api/stacks`, `GET /api/stacks/{id}`, `GET /api/stacks/{id}/file`, or the container inspect.
  - `GitConfig.Authentication.Password` is `""`. `Username` is returned.
  - 2.39.9 also returns `AuthorizationType` and `GitCredentialID`.
  - Source: 2.39.9 blanks the password in `stack_list.go` (lines 86–88) and `stack_inspect.go` (lines 94–96), https://github.com/portainer/portainer/blob/2.39.9/api/http/handler/stacks/stack_list.go. 2.45.5 fills `GitConfig` from its `Source` record without the password (tested).
- **Credentials written into the URL** (`http://user:pw@host/...`, `RepositoryAuthentication=false`):
  - **2.39.9 returns them in `GitConfig.URL`** in the create response, `GET /api/stacks` and `GET /api/stacks/{id}`.
  - 2.45.5 returns the URL without user-info and `Authentication=null`.
- **Other fields:**
  - `GitConfig` keys: `URL`, `ReferenceName`, `ConfigFilePath`, `ConfigHash`, `TLSSkipVerify`, `Authentication`.
  - The stack keys add `WorkflowID` on 2.45.5 (`out/k10-<version>-git-stack-keys.txt`).
  - `Type=2`, `EntryPoint=docker-compose.yml`, `ProjectPath=/data/compose/<Id>`, and that path is the `working_dir` label. So the K3 three-part match holds for git stacks.
  - `GET /api/stacks/{id}/file` returns the repository's compose file.
- **At rest:** the password is in Portainer's `/data/portainer.db` (2.45.5, file name only). That is not Ferryway's concern; it is noted for the security page.

## K11 – Portainer over HTTPS (tested on 2.45.5 and 2.39.9)

- **The certificate Portainer generates** (port 9443, stored in `/data/certs/cert.pem` and `key.pem`):
  - Self-signed, with an empty subject and issuer.
  - SAN `DNS:localhost, IP:0.0.0.0` only.
  - `CA:FALSE`, key usage digital signature, extended key usage server auth.
  - Valid 5 years.
  - Key: ECDSA P-384 (2.45.5) or P-256 (2.39.9).
- It survives `docker restart` and a recreate on the same data volume (same SHA-256 fingerprint).
- `GET /api/ssl` returns `{certPath, keyPath, selfSigned: true, httpEnabled: true}`, and plain HTTP on 9000 stays open by default.
- **What a client in the central's runtime can do** (Python 3.13.18, OpenSSL 3.5.9; `create_default_context()` has `VERIFY_X509_STRICT` on). Each row was tried by the container name and as `localhost`:

  | Trust setting | By the container name | As `localhost` |
  | --- | --- | --- |
  | Generated certificate as the only `cafile`, hostname check on | refused: hostname mismatch | ok |
  | Same, hostname check off | ok | ok |
  | Certificate kept from the first probe ("pinned") as the only `cafile`, hostname check off, after restart and after recreate | ok | ok |
  | Same pinned certificate after Portainer was switched to a certificate from an invented CA (`--sslcert/--sslkey`) | refused: unable to get local issuer certificate | refused |
  | That invented CA as `cafile`, hostname check on (SAN = container name) | ok | refused: hostname mismatch |

- A self-signed certificate with `CA:FALSE` is accepted as a trust anchor by this Python/OpenSSL.
- So the generated certificate can be trusted by name only by keeping it as the sole trust anchor with the hostname check off ("pinning"). A changed certificate is then refused (negative control above). A real name with hostname check works only with the admin's own certificate (flags `--sslcert`/`--sslkey`, source https://github.com/portainer/portainer/blob/2.45.5/api/cli/cli.go; `--http-disabled` closes port 9000).

## K12 – helper container capabilities (tested)

The helper profile was `--network none`, read-only rootfs, `no-new-privileges`, tmpfs `/tmp`, a read-only bind at the same path, and root uid. The fixture was a 0700 directory and a 0600 `.env` owned by uid 1234, a 0700 subdirectory with a 0400 file owned by uid 2000, and a 0000 root file.

| Capabilities | `CapEff` | List / read every file | Write to the mount |
| --- | --- | --- | --- |
| `CapDrop ALL` | `0` | denied | denied |
| `CapDrop ALL` + `DAC_READ_SEARCH` | `0x4` | ok | denied (read-only mount) |
| `CapDrop ALL` + `DAC_OVERRIDE` (comparison) | `0x2` | ok | denied |

`DAC_READ_SEARCH` bypasses file read and directory search permission checks only (https://man7.org/linux/man-pages/man7/capabilities.7.html). It is enough, and it is narrower than `DAC_OVERRIDE`.

## K13 – Compose without the Docker CLI (tested)

`docker/compose-bin:v5.8.0` is a scratch image holding only `/docker-compose`, byte-identical to the release binary `docker-compose-linux-x86_64` v5.8.0. It stands in for the agent's scratch image.

- **With the socket:** the binary alone (no Docker CLI, no `DOCKER_HOST`, no `HOME`, no config dir) runs `up -d` and `ps` on this host. The default host is `unix:///var/run/docker.sock`. The labels carry `version=5.8.0`.
- **Definition helper profile** (no socket, no network, read-only rootfs, `CapDrop ALL` + `DAC_READ_SEARCH`, `no-new-privileges`, tmpfs `/tmp`; files owned by uid 1234, `.env` and env files 0600, directory 0700): `config --hash '*'` equals both services' labels in these cases:
  - plain;
  - for a project deployed with `--env-file`, with `--env-file` given (this was untested in K2);
  - with `HOME=/nonexistent`;
  - with `DOCKER_CONFIG` pointing nowhere.
  - Without `DAC_READ_SEARCH` it fails with "permission denied".
- The same file answers `docker-cli-plugin-metadata` (plugin mode) and `version` (standalone mode). Standalone use is documented at https://docs.docker.com/compose/install/standalone/.
- **Size** (uncompressed / gzip -9):

  | File | amd64 | arm64 |
  | --- | --- | --- |
  | Compose 5.8.0 | 32.8 / 11.2 MiB | 30.7 / 10.0 MiB |
  | Docker CLI 29.10.0, static (from `download.docker.com/linux/static/stable`) | 33.0 / 10.5 MiB | 31.0 / 9.4 MiB |

  The agent image is 13.7 MiB today. Shipping the CLI as well would add about 33 MiB and buy nothing tested here.

## Open questions

1. A real `docker build` image (`Identity.Build`) was not tested; the classic image store was run in K8, but without builds. How to recognise "built locally" without `Identity` is still open.
2. Resolved by K8: a real Engine 28.0.4 daemon was run in privileged Docker-in-Docker.
3. The K2 hash needs Compose newer than 5.0.1. Options: pin a newer CLI image, or use the Compose library. The first fixed version is unknown, and so is whether hashes match across older Compose versions.
4. Resolved by K10: `Authentication.Password` is always blanked. On 2.39.9, credentials written into the repository URL are returned in `GitConfig.URL`.
5. What NFS and CIFS volumes do at container start with an unreachable server (timeout or hang) was not tested.
6. Hashes of projects deployed by Compose 2.x: 5.8.0 reproduces some of them, but not a service with a relative bind (K8, Compose 2.35.0). Older 2.x versions were not tried.
