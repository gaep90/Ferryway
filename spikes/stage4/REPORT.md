# Stage 4 – external behaviour checks (discovery and definitions)

Date: 2026-12-10. Host: Docker Engine 29.10.0 (API 1.57, minimum 1.40), containerd image store (`driver-type=io.containerd.snapshotter.v1`), x86_64, LXC.
Rerun: `./run-all.sh` (needs Docker and the pinned images; optional `HASH_IMG2=docker:<ver>-cli` adds a second Compose to K2). Logs, with host paths masked, go to `out/`.
All names and values are invented test data. Every Docker object is named `fwprep-*`, and only those are removed. No image is built.
Each claim is marked **tested** (with its script), **docs** or **source** (with a link), or **proposed**.

## Versions tested

| Tool | Version | How |
| --- | --- | --- |
| Docker Engine | 29.10.0, API 1.57 | host daemon |
| Compose (agent-like) | 5.0.1 | `docker:29.1-cli`, with the socket and the work dir mounted at the same absolute path |
| Compose (comparison) | 5.8.0 (host plugin), 5.7.1 (`docker:29.10.0-cli`) | K1 case 10, K2 |
| Portainer CE | 2.45.5, 2.39.9 | `portainer/portainer-ce` |
| Test containers | busybox 1.37 | `busybox:1.37` |

## Results

| # | Check | Script | Result |
| --- | --- | --- | --- |
| K1 | Compose labels for each way of starting a project | `k1-compose-labels.sh` | PASS. The default `.env` leaves no label. `depends_on` order is not stable |
| K2 | Detecting "definition moved" and "definition changed" | `k2-definition-drift.sh` | PASS. The config-hash method works; mtime does not. The hash needs Compose newer than 5.0.1 |
| K3 | Portainer stack containers, matching, `GET /api/stacks` | `k3-portainer.sh 2.45.5`, `k3-portainer.sh 2.39.9` | PASS on both |
| K4 | Local, NFS, CIFS and bind-backed volumes; bind mounts | `k4-volumes-binds.sh` | PASS. The CIFS password is visible in `volume inspect` |
| K5 | Locally made images versus pulled images | `k5-local-images.sh` | PASS. `RepoDigests` is not a signal on the containerd store |
| K6 | Health, restart policy, start order through the API | `k6-health-order.sh` | PASS. The Engine ignores `depends_on` but enforces `network_mode: service:x` |
| K7 | API versions, and Engine 28 as the minimum | `k7-api-versions.sh` | PASS at the API level only. No Engine 28 daemon was run |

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
- **Git stacks (source, not tested):**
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
- **What changes at API 1.48** (tested via `/v1.48` on this daemon; these are 29's down-converted answers, not Engine 28's own):
  - Image `Identity` is missing.
  - `GraphDriver` appears instead of `Storage`.
  - The old `NetworkSettings.IPAddress`, `Gateway` and similar fields are present.
  - At 1.57, empty image `Config` fields are omitted, so parsers must treat missing keys as empty.
- **Clients pinned to `DOCKER_API_VERSION=1.48` (tested):** `docker` CLI 29.10 and Compose 5.0.1 work.
- **Agent:** its `go.mod` has no Docker client module yet.

## Open questions

1. A real `docker build` image (`Identity.Build`) and the classic image store, which Engine 28 hosts often use, were not tested. How to recognise "built locally" without `Identity` is still open.
2. A real Engine 28 daemon was not run. It would need a privileged nested daemon on this LXC host.
3. The K2 hash needs Compose newer than 5.0.1. Options: pin a newer CLI image, or use the Compose library. The first fixed version is unknown, and so is whether hashes match across older Compose versions.
4. Portainer git stacks were not tested offline. Whether `GET /api/stacks` returns or redacts `Authentication.Password` is unknown.
5. What NFS and CIFS volumes do at container start with an unreachable server (timeout or hang) was not tested.
