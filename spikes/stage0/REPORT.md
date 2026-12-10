# Stage 0 – external tool checks

Date: 2026-12-10. Host: Docker Engine 29.10.0 (API 1.57), Compose v5.8.0, x86_64, LXC.
Rerun: `./run-all.sh` (needs Docker; pulls pinned images). All values are invented test data.

## Versions tested

| Tool | Version | Image |
| --- | --- | --- |
| restic | 0.20.0 | `restic/restic:0.20.0` |
| rclone | 1.76.1 | `rclone/rclone:1.76.1` |
| nginx | 1.31.11 | `nginx:1.31.11-alpine` |
| Caddy | 2.11.9 | `caddy:2.11.9` |
| Portainer CE | 2.45.5 LTS, 2.39.9 LTS | `portainer/portainer-ce` |
| Compose (in agent-like container) | 5.0.1 | `docker:29.1-cli` |

## Results

| # | Check | Script | Result |
| --- | --- | --- | --- |
| C1 | `rclone serve restic --append-only` refuses delete and overwrite | `c1-e2-rclone-append-only.sh` | PASS |
| C2 | Proxy: client cert, per-request permission, streaming (nginx vs Caddy) | `c2-proxy.sh` | PASS both |
| C3 | `restic restore --delete` gives an identical volume | `c3-restore-delete.sh` | PASS |
| C4 | Interrupted backup reuses uploaded data | `c4b-resume-after-index-flush.sh` | PASS, partial (see notes) |
| C5 | Portainer API: read file, stop, start, delete stack | `c5-e3-portainer.sh` | PASS both versions |
| C6 | Compose adopts volumes created with its labels | `c6-compose-precreated-volume.sh` | PASS |
| C7 | Recreated macvlan works with fixed IPs | `c7-macvlan-recreate.sh` | PASS, single host |
| C8 | Agent recreates a Compose stack from saved files | `c8-compose-from-agent.sh` | PASS (CLI plugin) |
| E1 | Repo password and client cert reach the service container without disk or `docker inspect` | `e1-service-container-secrets.sh` | PASS |
| E2 | Several repositories behind one `rclone serve restic` | `c1-e2-rclone-append-only.sh` | PASS |
| E3 | Agent container installed through the Portainer Docker proxy | `c5-e3-portainer.sh` | PASS both versions |
| E4 | Restore with read-only access to the repository | `e4-readonly-restore.sh` | PASS with `--no-lock` |

## Notes per check

**C1.** Raw `DELETE` of a snapshot file: 403. `POST` over an existing key file: 403. `restic forget`: refused. Lock files: create and delete allowed (200). Matches https://rclone.org/commands/rclone_serve_restic/.

**C2.** Both proxies: no client cert or cert from another CA refused (nginx answers HTTP 400 after the handshake, Caddy fails the TLS handshake); per-request auth sub-request (44 calls for a 400 MB backup); client-supplied identity header overwritten; WebSocket upgrade with mTLS works; revocation effective on the next request. Throughput, 400 MB random data, two runs on the same host: run 1 direct 2.4 s / nginx 2.6 s, direct 2.7 s / Caddy 3.0 s; run 2 direct 3.4 s / nginx 3.4 s, direct 4.0 s / Caddy 5.0 s. Caddy overhead 11–25%, nginx 0–8%; not a benchmark. Config: `proxy/nginx.conf`, `proxy/Caddyfile`; stub permission endpoint: `proxy/auth_stub.py`.

**C3.** Compared type, mode, owner, size, mtime (files and dirs), symlink target, hard-link count, sha256. Changed, added and deleted files, chmod, chown and symlink retarget all reverted.

**C4.** restic flushes an intermediate index every 10 minutes or 50,000 blobs (restic v0.20.0 source `internal/repository/index/index.go:104-105`). Data uploaded before the first flush is not reused: a run killed after 204 MiB re-uploaded all 381 MiB (`c4-resume-backup.sh`, kept as evidence). After a flush, the second run added 296 of 403 MiB. A hard-killed run leaves a lock that plain `restic unlock` keeps (different container hostname, younger than 30 min); `unlock --remove-all` removes it and is allowed in append-only mode.

**C5.** Endpoints used: `GET /api/stacks`, `GET /api/stacks/{id}/file`, `POST /api/stacks/{id}/stop|start?endpointId=`, `DELETE /api/stacks/{id}?endpointId=`, `POST /api/stacks/create/standalone/string?endpointId=`, header `X-API-Key`. Findings: Portainer stack "stop" removes the containers (they do not stay stopped); in 2.45.5 deployment is asynchronous and `stop` answers 409 "Stack deployment is in progress" until it ends; both versions require a setup token from the logs (`X-Setup-Token`) to create the first admin. Engine ID for node matching: `GET /api/endpoints/{id}/docker/info` field `ID`.

**C6.** Volume created with labels `com.docker.compose.project=<project>` and `com.docker.compose.volume=<name>`: adopted, no warning, data kept. Without labels Compose warns "already exists but was not created by Docker Compose".

**C7.** Network settings read with `docker network inspect` (driver, options, IPAM, labels), network removed, recreated from those settings only: identical settings, fixed IP kept, reachable. Limit: one host, dummy parent interface, RFC 5737 addresses; not tested across two real nodes.

**C8.** Compose CLI plugin run in a container with the Docker socket and the working dir mounted at the same absolute host path: `.env` applied, relative binds resolve to host paths, Compose labels identical to the original deployment. Library route not built: https://docs.docker.com/compose/compose-sdk/ documents `github.com/docker/compose/v5` but requires pinning `github.com/docker/cli v28.5.2+incompatible`, conflicting with Docker CLI/client 29+ (`github.com/moby/moby`).

**E1.** Secrets passed on the container's stdin (line 1 password, then PEM bundle), written to a `tmpfs` (`/run/fw`, mode 0700); password exported only to the restic process. Not found in `docker inspect`, `docker logs`, `docker diff`. A read-only rootfs needs `tmpfs` also for restic's cache (`/root/.cache`) and temp packs (`/tmp`), or `--no-cache`.

**E2.** One rclone process, repositories selected by URL path (`/stack-a/`, `/stack-b/`); each sees only its own snapshots. Isolation between nodes is the proxy's job (C2).

**E3.** Pull image, create (socket bind, state volume, read-only rootfs, restart policy, env) and start through `/api/endpoints/{id}/docker/...`.

**E4.** With only GET/HEAD allowed, `restic restore` fails (needs to write a lock); `restic --no-lock restore` succeeds; backup refused.
