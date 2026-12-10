# Stage 3 design – agent channel, enrolment, certificates

Contract for stage 3. Behaviour source: specification sections "Canale agente-centrale",
"Agente", "Installazione e configurazione" (aggiungere un nodo, togliere un nodo, porte),
"Sicurezza". Message schema: `proto/ferryway/agent/v1/channel.proto` (fixed; extend only by
adding fields). Stage 0 evidence: `spikes/stage0/REPORT.md` (C2, Caddy chosen).

## Topology

```
agents --mTLS--> Caddy :8443 (agent port, published directly, no TLS-terminating proxy in front)
                   ├─ /agent/v1/enroll   -> app internal :8081   (no client cert required)
                   ├─ /agent/v1/channel  -> app internal :8081   (WebSocket, client cert required)
                   └─ /repo/*            -> 403 in stage 3 (stage 5: forward_auth + rclone)
browser --HTTPS (user's reverse proxy)--> app :8080 (UI + /api/v1)
```

- The app listens on two ports: `8080` (UI/API) and `8081` (agent endpoints, internal network
  only, never published). Agent endpoints are not mounted on 8080 and vice versa.
- Caddy TLS: server cert issued by the private CA for `agent_host` (setup globals), chain includes
  the CA cert; `client_auth { mode verify_if_given; trust_pool file <ca.pem> }`. Routes other than
  `/agent/v1/enroll` reject requests without a verified client cert (403). Caddy overwrites and
  forwards `X-Ferryway-Client-Serial`, `X-Ferryway-Client-Fingerprint` (SHA-256 hex of the leaf
  DER) and `X-Ferryway-Client-Verified: 1` to the app; client-supplied copies are dropped.
- The app accepts identity headers only from the internal port (8081), never from 8080.
- Files Caddy needs (server cert/key, CA cert) are written by the central into
  `{data_dir}/pki/agent-endpoint/` (key 0600, readable by the Caddy container through a shared
  volume and a shared group id). The central rewrites them when `agent_host` changes or the
  server cert is within 30 days of expiry and asks Caddy to reload (admin API on a Unix socket
  shared through the volume, or file-watch; pick one and document it).
- Caddy version 2.11.9 pinned. Caddyfile template in `deploy/central/Caddyfile`.

## Enrolment

1. Admin: `POST /api/v1/nodes/enrollment` (admin, step-up) `{name}` → `{token, expires_at,
   command, ca_fingerprint, agent_url}`. Token: 32 random bytes, base64url; stored as SHA-256 hash
   with `expires_at = now + 15 min`, `used_at`. `command` is the `docker run` line with invented
   placeholders filled from settings: image, env `FERRYWAY_CENTRAL_URL`, `FERRYWAY_ENROLL_TOKEN`,
   `FERRYWAY_CA_FINGERPRINT`, socket mount, state volume, `--read-only`, `--restart unless-stopped`,
   `--security-opt no-new-privileges`. The token appears only in this response and in the command.
2. Agent starts with central URL, token, CA fingerprint (SHA-256 of CA DER, hex, colons optional).
3. Agent opens TLS to the agent port and verifies the server chain: the presented chain must
   contain a CA cert whose SHA-256 equals the pin, the leaf must chain to it and match the host.
   Nothing is sent before this check passes. The CA cert is then saved in the state dir.
4. Agent generates an ECDSA P-256 key in the state dir (0600, never leaves the node) and sends
   `POST /agent/v1/enroll` JSON `{token, csr_pem, node_name, agent_version, docker_version,
   docker_engine_id, architecture}`.
5. Central (one DB transaction): token hash exists, not used, not expired → mark used, create
   `Node` (status `active`), issue cert (90 days, CN = node UUID, URI SAN `urn:ferryway:node:<uuid>`,
   clientAuth EKU, random 128-bit serial), store `Certificate` row → `{node_id, certificate_pem,
   ca_pem}`. Any failure: 401 with a generic message, audit entry, token burnt if it existed.
   10 requests/min per IP.
6. Agent stores cert, then connects to the channel with it. From then on only the cert is used;
   the token env var is ignored if a cert exists.

## Channel

- `GET /agent/v1/channel` WebSocket, binary frames, one `Frame` per message, max 4 MiB.
- Central identifies the node from the forwarded fingerprint → `Certificate` (status `active`,
  not expired) → `Node` (not revoked). Unknown/revoked: send `Refused` then close (code 4403).
- First frame from the agent must be `Hello` within 10 s. Version negotiation: highest common
  version among central `{1}` (constant `SUPPORTED_PROTOCOL_VERSIONS`, current + previous);
  none → `Refused{PROTOCOL_VERSION, "agent speaks [...], central speaks [...]; update the agent"}`.
- `Welcome{protocol_version, central_time, node_id, log_acks}` then the agent sends `Resync`
  (empty in stage 3) and heartbeats every 30 s. Node fields updated from Hello.
- One connection per node: a new connection supersedes the old one (old gets `Refused{SUPERSEDED}`
  and is closed). Each connection has a connection id; closing an old connection never changes the
  status set by the newer one.
- Node reachability: `last_seen_at` updated on every frame. `reachable` = connection open and last
  frame < 90 s ago. A monitor task checks every 15 s; a node unreachable for 10 min triggers the
  alert hook (stage 7, keep a TODO function `alerts.node_unreachable(node)`).
- Clock skew: if |central_time − agent_time| > 60 s, log and show a warning on the node (certs
  depend on clocks).
- Revocation: `POST /api/v1/nodes/{id}/revoke` (admin, step-up, typed node name in body) → node
  `revoked`, active cert `revoked`, open channel closed immediately (`Refused{REVOKED}`), audit.
  `DELETE /api/v1/nodes/{id}` (admin, step-up, typed name) only after revoke; keeps history rows
  (soft delete). Response includes the command to remove the agent container by hand.
- Renewal: the agent sends `CertificateRenewalRequest{csr}` when 2/3 of the lifetime has passed
  (and retries every hour); new key generated for each renewal. Central issues a new cert
  (status `pending`), replies `NewCertificate`. Agent stores key+cert atomically, replies
  `CertificateInstalled{serial}`; central marks new `active`, old `superseded`, then closes the
  channel so the agent reconnects with the new cert. A cert not renewed 14 days before expiry
  triggers the alert hook (TODO for stage 7). Lifetime is a setting (default 90 days, tests may
  shorten it).
- Agent reconnect: exponential backoff 1 s → 60 s with full jitter; reset to 1 s after 60 s of
  stable connection. Refused{REVOKED|UNKNOWN_NODE} → stop reconnecting fast: retry every 10 min
  and log clearly. Refused{PROTOCOL_VERSION} → retry every 10 min.

## Data model (new)

- `Node`: id, name (unique among non-deleted), status (`active` | `revoked`), deleted_at,
  agent_version, protocol_version, docker_version, docker_api_version, docker_engine_id,
  architecture, last_seen_at, connected (bool, informational), clock_skew_ms, docker_reachable,
  docker_error, created_at. Portainer fields reserved for stage 4: `portainer_instance_id`,
  `portainer_endpoint_id` (nullable).
- `Certificate`: id, node_id, serial (hex, unique), fingerprint_sha256 (unique), not_before,
  not_after, status (`pending` | `active` | `superseded` | `revoked`), created_at, revoked_at.
  At most one `active` per node (enforced in code and by a partial unique index where supported;
  test it on both databases).
- `EnrollmentToken`: id, name, token_hash (unique), created_by, expires_at, used_at, node_id.
- Migrations via `./dev py-migration`.

## Agent (Go, `agent/`)

- Packages: `internal/config` (env + flags; never log the token), `internal/state` (state dir
  `/state`: `key.pem` 0600, `cert.pem`, `ca.pem`, `node.json`; atomic writes), `internal/tlsclient`
  (pinning + client cert), `internal/enroll`, `internal/channel` (WebSocket client with
  `github.com/coder/websocket`, frame codec, heartbeat, reconnect, renewal), `internal/dockerx`
  (Docker client `github.com/moby/moby/client`, version/info, continuous health check every 15 s),
  `cmd/ferryway-agent`.
- Container image `deploy/agent/Dockerfile`: multi-stage, static binary, final image distroless or
  scratch + CA certs, non-root not possible because of the Docker socket (document why), read-only
  rootfs, no ports. restic and the Compose plugin are added in later stages.
- No listening ports, no host network. Logs: structured (slog JSON), never the token, keys or certs.
- Graceful shutdown on SIGTERM.

## Central changes

- `channel/` package: connection registry, frame handling, version negotiation, heartbeat monitor.
- `pki` additions as needed (issue from CSR, server cert for agent endpoint).
- Nodes API: `GET /nodes`, `GET /nodes/{id}`, enrolment, revoke, delete. Observer can read.
- Live updates WebSocket for the UI is NOT in stage 3 (polling every 5 s on the nodes page is fine).

## Deploy (`deploy/central/`)

- `Dockerfile` (multi-stage: build web with node:24-alpine, install central with uv into
  python:3.13-slim, run as non-root, tzdata present, serve web dist from the app via
  `FERRYWAY_WEB_DIR`).
- `compose.yaml`: services `app` and `caddy`, volumes `data`, `caddy-data`; app 8080 published,
  caddy 8443 published, 8081 internal only. Invented example values only. Images built locally,
  never pushed.

## Web UI

Nodes page: list with status (text + icon: connected, unreachable, revoked), agent/Docker versions,
"agent outdated" badge when protocol_version < current, last seen, clock-skew warning. "Add node":
name → shows the command with a copy button and a 15-minute countdown; the Portainer option is shown
disabled with "available later". Revoke / delete with typed name + step-up dialog. en + it.

## Tests

- Python unit/API: enrolment (valid, reused token, expired token, wrong token, rate limit), cert
  issuance fields, revocation closes the live channel, superseding connection, version refusal,
  heartbeat/unreachable timing (time travel), renewal state machine, identity headers ignored on
  port 8080. SQLite and PostgreSQL.
- Go unit: pinning (right pin, wrong pin, missing CA in chain), state atomic writes, backoff
  bounds and reset, renewal timing, codec.
- E2E (`./dev e2e`, `tests/e2e/`): build images locally, `docker compose up` central + caddy,
  complete setup through the API (TOTP computed in the test), create an enrolment token, start an
  agent container, assert node connected; reuse the token → refused; revoke → channel closed within
  2 s and reconnects refused; short cert lifetime → renewal happens and node stays connected;
  stop/start caddy → agent reconnects; tear down everything.
  Acceptance tests closed: P1 (pasted command part), P2, P3 (channel part).

## Changes after the stage 3 review

Decisions taken while fixing the review findings; they refine the contract above.

- Internal port 8081: reachability is not proof of being Caddy. The central creates
  `{data_dir}/pki/agent-endpoint/proxy.secret` (0600) and Caddy sends it as
  `X-Ferryway-Proxy-Auth` (`{file.*}` placeholder, read per request); the internal app refuses
  any request without it (403, WebSocket refused before accept). In Compose, app and caddy share
  an extra `agent-endpoint` network (`internal: true`) and the upstream is an alias that exists
  only there. The image declares `EXPOSE 8080` only. The host side of the agent port mapping is
  `${FERRYWAY_AGENT_PORT:-8443}` and must equal the agent port entered in setup.
- Enrolment: no global rate limit (only 10/min per address), so a few addresses cannot block
  every enrolment. A new enrolment for a name ends the earlier unused token of that name
  (`name_taken` only for live nodes). Agent-reported text is cleaned of control characters
  (NUL included) before it is stored; database errors are refused like any other failure.
- Channel: `identify` only reads; a pending certificate is activated after Hello, under the node
  lock, with a conditional update in the same transaction that registers the connection.
  Offered protocol versions above 65535 or beyond 16 entries are ignored. `last_seen_at` is kept
  in memory per frame and written at most every 10 s and at disconnect (the API shows the
  in-memory value); heartbeats are stored at most every 5 s; more than 500 frames in 10 s close
  the connection (1008). The monitor closes a connection whose certificate expired.
- Renewal throttling: refused unless the connection's certificate is active, not expired and at
  two thirds of its lifetime minus min(1 h, lifetime/10); at most one request per node every
  min(10 min, lifetime/12). The "not renewed" alert window is min(14 days, lifetime/6).
- Certificate lifetime setting: at most 90 days (specification, decided 10 Dec); only shorter
  values (tests) can be set.
- Enrolment command adds `--cap-drop ALL` (checked by `./dev e2e`).
- Revocation also returns `removal_command`, shown by the UI. `NodeOut.docker_outdated` flags a
  Docker Engine major version below 28 (specification: minimum 28, still to be tested).
- Agent: when the dial fails and the local certificate is past NotAfter (Caddy refuses it in the
  TLS handshake), retry every 10 minutes like `Refused{UNKNOWN_NODE}`.
- Channel admission (second review): before the WebSocket is accepted, at most 256 channel
  handlers run at once and at most 2 connections per client certificate may be unregistered
  (before Hello, or being refused); beyond that the handshake is refused (403) and the agent
  retries with backoff. A registered connection does not count, so reconnecting is never
  refused by the per-certificate limit. Hello is limited to 64 KiB; besides 500 frames, at most
  64 MiB may arrive in 10 s. The agent server names uvicorn's `websockets-sansio` protocol,
  which reads one message ahead of the app at most (`ws_max_queue` does not apply);
  `limit_concurrency` is not used because WebSocket upgrades bypass it.
- Hello re-reads the connection's certificate under the node lock: `pending` is activated,
  `active` is accepted as is (a `CertificateInstalled` handled on the previous connection may
  have activated it after identification), anything else is refused.
- Web sessions: requests marked `X-Ferryway-Background: 1` (timer-driven refreshes such as the
  nodes page polling) need a valid session but do not refresh its idle timer, so an open page
  alone does not keep a session alive past 30 idle minutes.
- Agent enrolment: only HTTP 401 means the token was refused; 403 (the central's proxy) is
  retried with backoff. The node key is generated once and reused by retries and restarts until
  enrolment succeeds. When an attempt may have reached the central but its answer was lost, the
  retry still gets 401 (the token is strictly single-use, as the specification says; owner
  confirmed on 10 Dec that no same-key retry is allowed); the agent then logs that the first attempt may have succeeded and that the node
  must be revoked, deleted and added again. `FERRYWAY_CENTRAL_URL` may not carry a path: the
  agent port routes only `/agent/v1/*`.
