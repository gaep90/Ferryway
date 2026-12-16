# Stage 12 design – phase 1 closing

Contract for stage 12, the last stage of phase 1. Behaviour source: specification sections
"Sicurezza" (altri requisiti), "Interfaccia web" (lingue, pagine, regole), "Progetto pubblico"
(repository contents, documentation, versions, telemetry, nothing specific in the code),
"Tecnologie e struttura del repository" (regole di sviluppo), "Perdita del centrale e recupero"
(la chiave non si perde di vista), "Installazione e configurazione" (aggiornamenti) and "Fasi di
sviluppo e criteri di accettazione" (phase 1 content and the 18 phase 1 acceptance tests, called
P1–P18 here in the order the specification lists them). Owner decisions used: phased development,
phase 1 = nodes, agents, backup and restore (4 Dec); interface in English and Italian from the
first version (10 Dec); secure defaults and nothing installation-specific in the code (1 Dec);
SECURITY page with private reporting (1 Dec); copyleft licence AGPL v3 (1 Dec,
legal check confirmed 15 Dec); anonymous telemetry present but off by default (4 Dec), and phase 3 by the phase table;
restic 0.20.0, rclone 1.76.1, Portainer LTS 2.45.x and 2.39.x, Docker Engine 28 minimum (10 Dec);
the specification and analysis stay out of the repository (10 Dec).

Inputs: the stage 2–4 designs in this folder, the designs of stages 5, 6, 7, the stage 10 agent
side and 11 (written on their own branches, merged by the integrator before this stage starts),
and the stage 8 (rounds, heartbeat), stage 9 (retention, prune, integrity check, maintenance
window) and stage 10 central (restore orchestration) designs in this folder. What this file
needs from stages 8 and 9 is marked **stage 8 requirement** or **stage 9 requirement** and
points to the part of their design that meets it. The pure modules `retention/policy.py` and
`schedule/times.py` (with their tests) already exist and are cited where they are used.

## Scope

In:
- The acceptance matrix: each of P1–P18 with the tests that prove it, what is missing after
  stages 4–11, and the phase 1 end-to-end scenarios that close the gaps.
- `./dev acceptance`: runs every suite and fails unless each of P1–P18 has at least one passing
  test tagged with it.
- P17: one canary registry and one scanner across every place a secret could surface.
- P18: dynamic-code coverage, a raw-text check, a pseudo-locale render test, a browser walk of
  every screen in both languages, locale-aware formatting.
- Security headers and CSP review; the "altri requisiti" of the specification, one by one.
- Gaps no earlier stage owns: "verify the master key" and its 6-month reminder, the Overview
  page, the remaining Settings items, the `agent_outdated` alert wiring, the copy of a PostgreSQL
  database before a schema migration, the OpenAPI document.
- Image hardening, SBOMs, third-party notices, a signing plan (not executed), dependency pins
  and the automatic update check.
- One version number for central, agent and interface; version 0.1.0 closes phase 1.
- Final pass on the public docs (README, install, manual, recovery, architecture, security,
  CONTRIBUTING, SECURITY, CHANGELOG) and an allow-list check for installation-specific values.
- The list of what stays for phases 2 and 3.

Out: new backup, restore or schedule behaviour (stages 6–11 own it; stage 12 only verifies and
wires); publishing images, signing them, pushing the repository to a public place, adding the
LICENSE file (owner-gated, see "Public project"); telemetry code (phase 3); live-update WebSocket
(Resolved 1).

## Resolved

Technical points settled here. None changes an owner decision.

1. **Live updates stay as polling in phase 1.** Every stage built pages that poll
   (`X-Ferryway-Background: 1`, stage 3), and the Activity page polls the log every 2 s by
   `after_seq` (stage 6), which meets "passi e log dal vivo". No UI WebSocket exists, so the
   rules "the WebSocket carries only event type and id" and "closes at logout and at session
   expiry" have no subject in phase 1. A test asserts that the 8080 app serves no WebSocket route.
   The live socket is listed under phase 3 refinements; when it comes, those rules apply as written.
2. **Phase 1 closes at version 0.1.0** (specification: major.minor.patch, the 0 series lasts
   until the end of phase 2, 1.0 comes with phase 3 closed). Phase 2 closes at 0.2.0; 0.x.y
   patches carry fixes only. Release candidates are `0.1.0-rc.N`. Details under "Versions".
3. **One version source.** A root file `VERSION` (SemVer text, one line). `./dev set-version
   <v>` writes it into `central/pyproject.toml` (PEP 440 form: `0.1.0rc1` for `0.1.0-rc.1`),
   `ferryway_central/__init__.py`, `web/package.json`; the agent and the recovery tool get it
   through `-ldflags` from `./dev images` and the Dockerfile build argument. A Python test fails
   when any of them differs from `VERSION`, and when `CHANGELOG.md` has no heading for a
   non-`-dev` version.
4. **Acceptance tags.** A test proving (part of) P*n* carries the token `[Pn]` in its name:
   pytest `@pytest.mark.acceptance("P12")` (the marker adds the token to the JUnit name), Go
   `t.Run("[P6] ...")`, Vitest `describe("[P18] ...")`, e2e scenario names in the runner's JSON
   report. `./dev acceptance` reads the JUnit/JSON reports of every suite it ran and prints the
   matrix; a P with no passing tagged test fails the command. The matrix in this file mirrors
   the tags; the tags are the source of truth.
5. **Leak test: one registry, one scanner, one exception table** (P17). Per-stage allow lists
   (`ONE_TIME` in `test_leak.py`, `CLEAR_ALLOWED` in `test_leak_stage4.py`, stage 5 and 7
   checks) move into `central/tests/leak/registry.py`; the per-stage tests keep their flows and
   call the shared scanner. Details under "P17".
6. **Dynamic UI codes are generated, not grepped by hand.** `./dev ui-codes` writes
   `web/src/i18n/codes.json` (committed, like stage 7's `notify/catalog.json`): every code the
   central can send that the UI turns into text. A Python test fails when the file is stale, a
   web test when a code has no message in a catalog. Details under "P18".
7. **No ESLint is added.** The raw-text check is a Vitest test using `@vue/compiler-sfc`
   (shipped with `vue`, already a dependency) to parse templates.
8. **Locale formatting has one entry point.** Dates, times, numbers, byte sizes and durations
   go through `web/src/lib/format.ts`, which passes the current locale to `Intl` and renders
   inside `<time datetime>` or `<data value>` elements. A static check forbids
   `toLocaleString`, `toLocaleDateString`, `toLocaleTimeString` and `Intl.*Format` outside that
   file. Absolute times are shown in the installation time zone (specification "orari"); the
   zone name is shown when it differs from the browser's. The one exception is a round's own
   times (next runs, planned time), shown in the round's stored zone and, when different, in the
   browser's (stage 8 Resolved 1 and Web UI).
9. **Log lines are not translated.** Operation log lines (agent step messages, restic error
   lines) and the last rclone error line shown to administrators (stage 5 resolved 13) are a
   technical record in English. Step names, states, failure codes and warnings around them are
   codes translated by the UI. The log panel is labelled as such in both languages.
10. **"Verify the master key" and its reminder are built here** (stage 11 left them to "a later
    stage"; the specification puts the function in Settings and the reminder every 6 months).
    See "Verify the master key".
11. **`agent_outdated` is wired here.** Stage 7 defined the hook; no stage calls it. Rule under
    "Agent version".
12. **The Overview page is built here** (it is still the stage 2 placeholder; stage 8 provides
    the run list `GET /schedule-runs` and stage 9 the maintenance counts
    `maintenance.overview_counts(db)`, neither builds the page). Content from the specification
    plus the stage 9 maintenance card; API under "API".
13. **PostgreSQL copy before a schema migration.** Today only a warning is logged (stage 2
    notes). Before upgrading a PostgreSQL schema the central writes a reflected export in the
    stage 11 portable format (`format_version` 1, every table, no deny list, columns read by
    reflection so the old schema is read as it is) to
    `{data_dir}/backups/ferryway-<UTC stamp>-<revision>.json`, mode 0600, never pruned
    (same rule as the SQLite copies). Encrypted columns stay encrypted. A failed export stops
    the startup before any migration runs (`StartupError`), like a failed SQLite copy.
14. **OpenAPI document.** Served at `/api/v1/openapi.json` to signed-in users of any role;
    `/openapi.json` is removed. Swagger UI and ReDoc stay off (they need third-party scripts the
    CSP refuses). `docs/api.md` explains how to fetch the document with a session and lists the
    CSRF and step-up headers.
15. **Certificate verification cannot be turned off** (specification, altri requisiti). No
    setting, API field or environment variable disables TLS verification anywhere: agent mTLS
    (Caddyfile generated from a template, never from settings), Portainer (pinned certificate or
    the admin's CA, stage 4), destinations (no `no_check_certificate`/`insecure` parameter is
    accepted by the stage 5 validator; the rclone environment builder never emits one), Telegram
    and webhooks (system CAs, stage 7). The three plain transports that exist by design – plain
    FTP and `http://` S3 endpoints (stage 5, warned and badged) and Portainer `allow_http`
    (stage 4, opt-in with a warning) – have no TLS to verify; they are listed in the security
    guide as weaker choices. A Python test walks the destination parameter tables, the Portainer
    schemas and the settings keys and fails on any key matching `insecure|skip_verify|
    no_check_certificate|verify` with a false-able value.
16. **Headers on both app ports.** The security-headers middleware also wraps the 8081 agent
    app (no CSP there: no browser reaches it). uvicorn runs with `server_header=False` on both
    ports; the Caddyfile removes `Server` on the agent port.
17. **HSTS only over HTTPS.** `Strict-Transport-Security: max-age=31536000` (no
    `includeSubDomains`, no `preload`: the operator's other hosts are not ours to decide) is sent
    when the request scheme seen after the trusted-proxy middleware is `https`. Over plain HTTP
    the header is absent (browsers ignore it there anyway).
18. **Third-party licence texts ship in the images.** restic (BSD 2-clause), rclone (MIT) and
    Compose (Apache 2.0) binaries are copied from their official images, so their licence texts
    are vendored in `deploy/licenses/<tool>-<version>/` and copied to
    `/usr/share/doc/ferryway/third-party/` in the images that hold them. The generated notices
    file (specification: "elenco generato in automatico delle licenze delle dipendenze") comes
    from the lock files (`./dev notices`, see "Images"). Built (16 Dec, branch `v0-notices`):
    the texts are fetched from the upstream repositories at the release tag (`SOURCE` in each
    folder: address and SHA-256); both images also carry `LICENSE` and the notices file in
    `/usr/share/doc/ferryway/`, the central the licence files of the npm packages of the
    interface (`third-party/web/`), the agent those of the Go modules linked into it and of the
    Go standard library (`third-party/go/`); the Python packages keep theirs in the venv.
19. **Owner-decided tool versions are frozen for the update bot.** restic 0.20.0, rclone 1.76.1,
    the Portainer lines 2.45.x/2.39.x used by the e2e and the Docker Engine 28 minimum (dind
    28.0.4) are `ignore` entries in the bot configuration. Bumping one is a manual change that
    reruns the tool checks of `spikes/` and needs the owner (the versions are owner decisions).
20. **Nothing installation-specific: allow-list, not deny-list.** A test scans tracked files
    for host names, e-mail addresses and IP addresses and accepts only the reserved example
    space and a short list of public documentation hosts (see "Public project"). A deny-list
    would have to name real values in a tracked file.

## Acceptance matrix (P1–P18)

"Now" = proven by tests of stages 2–11 (as their designs state). "Missing" = what stage 12 adds
or requires; S*n* are the phase 1 e2e scenarios below. A P is closed when every listed test,
tagged `[Pn]`, passes in one `./dev acceptance` run on the final images.

| P | Acceptance test (specification) | Now | Missing after stages 4–11 |
| --- | --- | --- | --- |
| P1 | A node enrols with the pasted command and through Portainer | Stage 3 e2e (`run.py api`, pasted command); stage 4 e2e (`stage4.py`, agent environment, Portainer 2.45.5, `FW_PORTAINER_VERSION=2.39.9` for the other line) | Rerun on the final images in S1, both Portainer lines |
| P2 | A used or expired token is refused | Stage 3 Python enrolment tests (reused, expired with time travel, wrong); stage 3 e2e (reused) | Tag only |
| P3 | A revoked node loses the channel at once and can no longer read or write data | Channel: stage 3 e2e (closed within 2 s, reconnect refused). Data: stage 5 `test_data_path.py` (`./dev py-test-data`, restic as the node through the deploy Caddyfile) | Containerised: the real agent's certificate, a grant live at revocation time, the next data request refused (S10) |
| P4 | A scheduled backup stops the stack, makes the copy, restarts it and records the downtime | Manual part: stage 6 e2e | Scheduled part: **stage 8 requirement**, met by the stage 8 e2e P4 scenario (a due round dispatches the stage 6 backup); rerun in S2 |
| P5 | Network unplugged during the copy: the stack restarts, the operation runs once | Stage 6 e2e P5 | Rerun in S4 |
| P6 | Node restarted during the copy: the stack restarts when the agent starts | Stage 6 e2e P6 (`docker kill` + `docker start` of the agent) | S4 adds a daemon restart: the node's dind engine container is restarted during the copy, so dockerd, the agent and the stack containers go through a real engine restart |
| P7 | Central off during the copy: the stack restarts, the outcome arrives when it is back | Stage 6 e2e P7 | Rerun in S4 |
| P8 | A node can neither delete nor overwrite a copy | Stage 5 `test_data_path.py` (raw DELETE, key overwrite, `forget` refused through Caddy and append-only rclone) | Containerised with the real agent certificate during a running backup (S3) |
| P9 | A node cannot read the repository of another node's stack | Stage 5 `test_data_path.py`, `test_destinations_authz.py` | Containerised with two real nodes (S3) |
| P10 | Central off at round time: round skipped, alert, no heartbeat | Pieces only: `schedule/times.py` (`check_runs`, no grace) and its tests; stage 7 `round_skipped` event and ping sender | **Stage 8 requirement**: skipped runs recorded at startup, `alerts.round_skipped` called, no success ping (the optional failure URL is called once, stage 8 Resolved 17); met by the stage 8 scheduler tests and e2e P10. End to end on the final images: S5 |
| P11 | Two stacks of the same node in the same round never run together | Stage 6 node lock (one long operation per node) and its Python tests | **Stage 8 requirement**: per-node sequential dispatch (one lane per node, stage 8 Resolved 5), met by the stage 8 run-engine tests and e2e P11; S2 checks non-overlapping stop windows |
| P12 | In-place restore gives volumes identical to the copy, checked with file hashes | Agent integration `agent/internal/restore/integration_test.go` (in place after changes, identical) | Stage 10 central orchestration and the standalone `stack.stop`/`stack.start` operations (stage 10 central design, answering agent integrator note 0) must be merged; its e2e P12 scenario, then S6 with SHA-256 manifests on the final images |
| P13 | Restore on another node recreates a working stack, with and without Portainer | Agent integration: recreate from the Docker description and from Compose files | Mode 3 orchestration and Portainer-side recreation: stage 10 central design and its e2e P13 scenarios (with and without Portainer); then S7 for both node kinds on the final images |
| P14 | After 8 simulated months the copies of 7 daily, 4 weekly, 6 monthly remain | `central/tests/test_retention_policy.py` (8-month simulation on the pure plan) | **Stage 9 requirement**: the same simulation on a real repository (snapshots with set times, `forget` by explicit ids, `prune`, then the listing equals the plan), met by stage 9's `test_retention_p14.py`; tag both |
| P15 | Central database deleted, rebuilt from key and destination, agents reconnect | Stage 11 Python with real restic (`./dev py-test-restic`): export, restore, CA key and TOTP secret unsealed | E2E S9: agents reconnect on their own, comparison report without differences |
| P16 | A volume is restored with only the offline tool and restic | `tools/recover` vector tests; the procedure in `docs/manual/recovery.md` (`docs/recovery.md` points there), run by hand (stage 11) | Automated S8 |
| P17 | No password and no definition in logs, alerts and API responses | Stage 2 `test_leak.py`, stage 4 `test_leak_stage4.py`, stage 5 leak test in `test_destinations_api.py`, stage 6 operation-log check, stage 7 leak check, stage 3/4 e2e log scans | One registry and scanner over every store (see "P17"), e2e sweep S11 |
| P18 | Every screen is complete in English and Italian | `web/src/__tests__/i18n.test.ts` (key parity, placeholders, static keys); stage 7 catalog parity | Dynamic codes, raw text, pseudo-locale render, browser walk of every screen (see "P18") |

The specification's development rule "an end-to-end test backs up and restores a stack and
compares the data" is S2 followed by S6.

### Phase 1 content not owned by an acceptance test

The phase table's phase 1 row, item by item, and where it lands:

| Item | Owner | Stage 12 check |
| --- | --- | --- |
| Installation, master key, users with 2FA | Stage 2 | Docs pass |
| Node enrolment, certificates, revocation | Stage 3, 4 | P1–P3 |
| Inventory and definitions | Stage 4 | P13 uses them; P17 canaries |
| Destinations and append-only repositories | Stage 5 | P8, P9 |
| Backup with stop and guaranteed restart | Stage 6 | P4–P7 |
| Rounds, skipped round, heartbeat | Stage 8 | P4, P10, P11 |
| Retention and integrity check | Stage 9 | P14; integrity alert in S11's alert list |
| Restore in three modes, recreation without Portainer | Stage 10 | P12, P13; mode 2 in S6 |
| Alerts on web, Telegram, webhook | Stage 7 | Payloads scanned in P17 |
| Catalog copy, recovery, offline tool | Stage 11 (+ stage 12: verify key) | P15, P16 |
| Interface in English and Italian | All | P18 |

### Pages of the specification and their owner

| Page | Owner | State expected at stage 12 start |
| --- | --- | --- |
| Overview | Stage 12 (Resolved 12) | Placeholder |
| Nodes | Stage 3, 4 | Built |
| Stacks (list, detail: components, copies, rounds, retention, definition versions, last tested restore) | Stage 4, 6, 8, 9 | Last tested restore: phase 3 (restore test); the field shows "not available in this version" |
| Rounds | Stage 8 | – |
| Activity | Stage 6 | Built by stage 6 |
| Restore wizard | Stage 10 | – |
| Migration wizard | Phase 2 | Absent |
| Destinations | Stage 5 | Built by stage 5 |
| Alerts (open, closed, channels) | Stage 7 | Built by stage 7 |
| Users | Stage 2 | Built |
| Audit log | Stage 2 | Built |
| Settings (language, time zone, agent address, heartbeat, telemetry, verify key, version) | Stage 2, 4, 8, 9, 11, 12 | Time zone, agent address (read-only), node settings, verify key, about: stage 12 (see "Web UI"). Round settings: stage 8; maintenance window and default retention: stage 9. Heartbeat is per round (stage 8; Settings links there). Telemetry: phase 3, not shown |

The browser walk (P18) takes its route list from the router; a Vitest test fails when a route
is missing from the walk list.

## Phase 1 end-to-end scenarios

`tests/e2e/phase1.py`, run by `./dev e2e` with `FW_E2E_PART=phase1` (or `phase1-a` … `phase1-c`
to split the run). Same harness as stages 3–4: images built locally, central and Caddy from
`deploy/central/compose.yaml`, two node engines `docker:28.0.4-dind` (node A with a Portainer
agent environment, node B without Portainer), Portainer CE at the pinned version, a local
destination on a named volume, and a fake HTTP server in the runner that records Telegram,
webhook and heartbeat requests. Every resource is named `fw-e2e-<id>-*` and removed at the end,
also on failure. Fixture stacks: `fw-e2e-db` (a database service with a healthcheck and a named
volume, an app depending on it, a bind folder), `fw-e2e-web` (two services, one volume) on node
A; `fw-e2e-app` (a Compose project started with Compose, one volume, a `.env`) and
`fw-e2e-solo` (standalone container with a volume) on node B. Invented secrets from the
canary registry are planted in their `.env`, `environment` and labels.

| Scenario | Steps | Asserts | P |
| --- | --- | --- | --- |
| S1 Enrol | Setup through the API; node A through Portainer, node B with the pasted command; same token again | Both connected; reuse refused | P1, P2 |
| S2 Scheduled round | Destination; round with `fw-e2e-db` and `fw-e2e-web` (both node A), `fw-e2e-app` and `fw-e2e-solo` (node B), time = next minute + 1, heartbeat URL on the fake server | Each operation `succeeded` with downtime recorded; on node A the stop-to-restart windows of the two stacks do not overlap (same on node B) (operation step times and the agent journal timestamps); the ping arrives once; the round summary alert exists | P4, P11 |
| S3 Data boundary | Throttled backup of `fw-e2e-web`; while it runs, the runner copies node A's and node B's key and certificate out of their state volumes (test-only access) and sends restic REST requests through Caddy | With node A's identity: DELETE of a snapshot file answers 403, and a POST of other bytes to the name of an existing `snapshots/` file and of an existing `data/` pack answers 403 (append-only refuses the overwrite; restic's REST protocol saves with POST); with node B's identity: GET of node A's repository config answers 403 | P8, P9 |
| S4 Interruptions | Stage 6 P5, P6, P7 checks called on the final images; P6 again with `docker restart` of node A's engine container | Stack restarted, one execution per id, real outcome recorded, `seq` without gaps | P5, P6, P7 |
| S5 Missed round | Round due in 2 minutes, with a success and a failure URL on the fake server; stop `app` and `caddy` before it, start them 2 minutes after | Round recorded `skipped` (`central_off`); one `round_skipped` alert open; no backup operation for its stacks; the fake server got no request on the success URL (no heartbeat) and exactly one on the failure URL (stage 8 Resolved 17) | P10 |
| S6 Restore in place | SHA-256 manifest (path, type, mode, owner, size, hash) of every included volume and bind folder of `fw-e2e-db`, taken inside the node engine after the backup; then files changed, added and deleted; in-place restore with step-up and typed name | Manifest after restore equals the one at backup time; the safety copy (`pre_restore`) exists; the stack is healthy. Mode 2 into new volumes: same manifest in the new volumes, stack untouched | P12 |
| S7 Restore elsewhere | Full-stack restore of `fw-e2e-web` (started with Compose on node A, not through Portainer) from node A to node B (no Portainer: recreated by the agent from the saved Compose files; a Portainer-made stack would take the description route, stage 10 point 12) and of `fw-e2e-app` from node B to node A (Portainer node: created through the Portainer API from the definition saved with the copy) | Both stacks healthy on their arrival node (`fw-e2e-app` also listed as a stack of node A's environment in Portainer); manifests equal; origins stopped with restart policy "no"; each stack row keeps id, repository and copies | P13 |
| S8 Offline tool | Stop the central; `ferryway-recover repo-password` with the master key text and the repository id; plain restic 0.20.0 restores one volume of `fw-e2e-db` from the S2 copy (by its snapshot id, not `latest`: S6 added a newer safety copy) into a new Docker volume | Manifest equal to the one taken at S2 time | P16 |
| S9 Lost database | Stop `app`, delete the SQLite file (variant: a fresh `data` volume with no key file); start; setup code from the log; "restore an existing installation" with the master key and the destination | Mode `ready`; both agents reconnect without a new command (same agent host); comparison report with no difference; a round runs afterwards | P15 |
| S10 Revocation | Throttled backup of `fw-e2e-solo` on node B (last, so S9 still has both nodes); revoke node B (step-up, typed name) during it | Channel closed within 2 s; the next restic request with node B's certificate answers 403; reconnects refused | P3 |
| S11 Leak sweep | After S1–S10 (in that order) | The P17 scanner over every collector | P17 |
| UI walk | `run.py ui` with `FW_E2E_PART=phase1`: every route in `en` and `it`, light and dark, desktop and phone width | See "P18" | P18 |

Edge cases: S3 and S10 need a live grant, so the backup is throttled (stage 6 test setting);
a request after the operation ended would be refused anyway and prove nothing. S5 must start
after a round time passed with the central off, not just slow: the runner checks the round's
planned time lies inside the stop interval. S9 keeps the agent host unchanged; a changed host
is the documented "rerun the install command" path, not tested.
S10 runs after S9 because a revoked node cannot reconnect after the database restore.

## P17: leak test

### Canary registry (`central/tests/leak/registry.py`)

Every invented secret a test plants or a flow creates is registered with its kind. Kinds:
user password, TOTP secret, recovery code, setup code, session token, master key, derived
repository password, catalog password, enrolment token, node private key, Portainer API key,
definition values (the stage 4 set in `secrets_fixtures.py`), destination secrets (password,
key, secret access key, SFTP private key), Telegram bot token, webhook header values, HMAC
secret, webhook and heartbeat URLs with a token. TOTP codes (6 digits) are not canaries: too
short to scan without false hits.

Forms searched for each canary: as is, JSON-escaped, URL-encoded, base64 and base64url at the
three byte offsets (edge characters trimmed), and for binary keys hex and base32 (grouped and
ungrouped). Canaries shorter than 12 characters are refused by the registry.

### Collectors

| Collector | Python suite | E2E (S11) |
| --- | --- | --- |
| Logs | Captured `logging` records of every flow | `docker logs` of app (includes rclone and restic child output), Caddy, every agent, Portainer excluded |
| API responses | Every response of every flow (body and headers); plus a crawl of every GET route of the OpenAPI document with known ids, as admin and as observer | Every response the runner received; the same crawl |
| Alerts | Alert rows, deliveries, rendered messages | `/alerts` API and every request the fake Telegram/webhook server received |
| Audit | Audit rows | CSV and JSON exports |
| Database | SQLite file, `-wal`, pre-migration copies; PostgreSQL rows (`./dev py-test-pg`) | SQLite file and `backups/` of the data volume |
| Catalog copy | The stage 11 export JSON | Newest catalog dumped with plain restic and the catalog password |
| Repository metadata | – | `restic snapshots --json` of every repository: tags, host names, paths |
| Agent state | – | Journal files and log spools in each agent's state volume |
| Containers | – | `docker inspect` of the agents and of every service container, captured while they run (polled by label `io.ferryway.component=service`) |
| Browser | – | `localStorage`, `sessionStorage`, IndexedDB and the rendered DOM after each wizard and dialog is left |

Edge case on the browser collector: the production build exposes no Pinia store, so the walk
cannot read store state. It reads the DOM after leaving each page (no secret field still
rendered) and the three storages; store clearing itself is a Vitest test per wizard (master
key, recovery codes, revealed definition, enrolment command).

### Allowed appearances (the only exceptions)

| Canary kind | Allowed in | Why |
| --- | --- | --- |
| Setup code | Central log, once, at WARNING | Owner decision of 10 Dec |
| TOTP secret | Responses of `POST /setup/admin`, enrolment answer of `POST /auth/login` | Shown once to enrol |
| Recovery codes | Responses of `POST /setup/admin/totp`, enrolment answer of `POST /auth/mfa` | Shown once |
| Master key | Response of `POST /setup/master-key` | Shown once |
| Session token | `Set-Cookie` of `POST /auth/mfa` | Cookie |
| Enrolment token | Response of `POST /nodes/enrollment` (and the command in it); the agent container's environment (`docker inspect`) | The pasted command carries it; ignored once a certificate exists |
| Definition values | Responses of `.../reveal` and `.../download`; containers of the fixture stacks themselves and recreated stacks | The user's own configuration, applied |
| Telegram token, webhook header values, HMAC secret | The request received by the configured fake server only (token in the bot URL path, header on the webhook) | That is their purpose |
| Webhook and heartbeat URLs | The request line received by the fake server only | Same |
| Repository password | Nowhere collected (channel frame and service-container stdin are not collectors) | – |
| Everything else | Nowhere | – |

A hit outside the table fails with: canary kind (never its value), collector, location (log
line number, route, table and column, file path) and form.

### Edge cases

- Encrypted columns and restic-encrypted data are scanned as bytes; a canary found there means
  the value was stored in clear.
- A masked view legitimately contains `***` and the key names; key names are not canaries.
- The stage 5 rclone error text (administrators only) is scanned like any other response.
- 422 answers omit FastAPI's `input` field (stage 2); the crawl sends planted values in bodies
  to check it.

## P18: interface complete in English and Italian

Checks, from cheapest to slowest:

1. **Catalog parity** (exists): same keys, no empty value, same placeholders, no vue-i18n
   special characters, every static key used in the source exists.
2. **Dynamic codes** (Resolved 6). `./dev ui-codes` collects, from the central's source:
   API error codes (an AST walk of `code="..."` arguments of the domain errors; a code built at
   run time fails the walk), and the members of the enums the API returns as display values:
   operation types, states and failure codes, step names, inventory warning codes, drift
   states, destination kinds, statuses and test steps, repository statuses, restore result
   codes, recovery difference kinds and error codes, round run statuses and item reason codes
   (stage 8), retention reasons, copy states, maintenance outcomes and reason codes (stage 9),
   restore check ids, phases and failure reasons (stage 10). Output `web/src/i18n/codes.json` `{namespace: [codes]}`. Server codes
   are snake_case and catalog keys camelCase, so the link is a lookup, not a naming rule:
   error codes go through `CODE_KEYS` in `web/src/lib/errors.ts` (exists), enum values through
   one `codeKey(namespace, code)` function in `web/src/lib/codes.ts` (to create; the per-page
   maps of stages 4–11 move into it). The web test requires, for every code of `codes.json`,
   a lookup result that exists in every catalog (an error code may map to a shared message,
   as `wrong_step` does today). Alert events keep stage 7's own export.
3. **Raw text in templates.** A Vitest test parses every `.vue` file with `@vue/compiler-sfc`
   and fails on a template text node containing a letter (Unicode `\p{L}`), and on a static
   value of `placeholder`, `title`, `alt`, `aria-label`, `aria-description`, or of the props
   `label`, `title`, `description`, `placeholder` of the project's components. Exceptions live
   in `web/src/i18n/raw-text-allow.json` (`file`, `text`, `reason`): the product name, units
   such as `TOTP`, command text inside `CommandBlock`.
4. **Pseudo-locale render.** A Vitest test builds a catalog `xx` from `en`, wrapping every
   message in `⟦…⟧` (placeholders kept), mounts every routed view and every dialog with the
   existing API fixtures, and walks the DOM: each text node and each of the attributes above
   must be empty, punctuation or digits, inside markers, inside a `<time>`/`<data>` element
   (formatted values, Resolved 8), or a string that appears in the fixtures (user data such as
   stack names). This catches strings hard-coded in scripts, which check 3 cannot see.
5. **Locale formatting.** The static check of Resolved 8, plus a unit test of `format.ts`:
   `it` gives `1.234,5` and day-month order, `en` gives `1,234.5`.
6. **Browser walk** (`web/e2e/phase1.spec.ts`, run by `./dev e2e-ui` against the phase 1
   scenario data): every route and every dialog reachable from it, in `en` and `it`, in light
   and dark theme. Fails on: any console error (the i18n `missing` handler logs one), a CSP
   violation (a `securitypolicyviolation` listener added with `addInitScript`), `<html lang>`
   not matching, any text node of the `it` run equal to an `en` catalog value that differs in
   `it` (a hard-coded English string), a status element without text (state not by colour
   only). At 390×844 for Overview, Nodes, Stacks, Activity and Alerts: no horizontal scroll
   (`scrollWidth <= innerWidth`). Screenshots go to `web/test-results/` (git-ignored) for review.

Server-side texts: channel messages come from the web catalogs (stage 7 `catalog.json`), so
they are covered by checks 1 and 2; a Python test renders every event in every language.

## Verify the master key

- `POST /api/v1/settings/master-key/verify` (admin) `{master_key}` → `{match: bool}`. The text
  is parsed like setup does (case, spaces and dashes ignored); comparison of the 32 bytes with
  `hmac.compare_digest`. A malformed text answers `{match: false}`, not 422 (no hint about the
  format of what was typed). Never logged; audit `master_key.verify` with outcome only.
- No step-up: the answer reveals nothing the admin does not already hold, and the specification's
  step-up list does not include it. Rate limit: 5 attempts per 15 minutes per user and 20 per
  central, then 429.
- A match sets the setting `security.master_key_verified_at` (UTC). The setup wizard sets it at
  `finish` (the key was just confirmed by typing two groups).
- Reminder: an hourly check (on the stage 7 worker's hourly tick, next to its purge; not the
  stage 9 maintenance window) opens the stage 7 lasting alert `master_key_check_due` (severity
  low, key `installation`, a new event beside stage 7's 16; stage 10 requests one more for a
  stack found running on the node it left; titles in both catalogs) when
  `now - master_key_verified_at > 182 days`; a match closes it. A central restored from a
  catalog (stage 11) gets `security.master_key_verified_at` = restore time (the key was typed).
- Settings page: a masked field with show/hide, "Verify", the result as text and icon, the date
  of the last verification, and the explanation that the key is never shown again.

## Agent version

- Hello carries `agent_version` (stage 3). On every Hello the central compares it with its own
  version (SemVer precedence). Agent older, or protocol version lower than current: open
  `alerts.agent_outdated(db, node, version)`; equal or newer: close it with
  `alerts.agent_up_to_date(db, node_id)` (stage 7 hooks). A pre-release `-dev` build on either
  side is never compared (node page shows "development build").
- Agent newer than the central (the update order was not followed): no alert; the node page
  warns "update the central first" (install guide, upgrades).
- The default of the `nodes.agent_image` setting is the agent image tag equal to the central's
  version, so a new enrolment installs the matching agent.

## Data model

No new table and no migration. New setting keys: `security.master_key_verified_at`. New alert
event `master_key_check_due` in stage 7's events table (code only). Settings exported by the
catalog copy as before.

## API (`/api/v1`)

| Method and path | Role | Notes |
| --- | --- | --- |
| `GET /overview` | all | `{last_round: {id, name, status, started_at, finished_at} \| null, stacks_without_recent_copy: [{id, name, node, last_complete_copy_at}], stacks_unscheduled: [...], nodes_unreachable: [{id, name, since}], destinations: [{id, name, used_bytes, free_bytes \| null}], alerts: {open, open_by_severity}, maintenance: {to_verify, not_checked_14d, prune_failed, unknown_copies}}`; `last_round` is the newest stage 8 run that is not `running`, a `skipped` (missed) run included (`status` as stage 8 defines it), `maintenance` comes from stage 9's `maintenance.overview_counts(db)` |
| `POST /settings/master-key/verify` | admin | see above |
| `GET /version` | public (exists) | unchanged: `{version}` only (the login page shows it) |
| `GET /about` | all signed-in | `{version, protocol_versions, restic, rclone, database: "sqlite" \| "postgresql"}`; restic and rclone as stage 5's `GET /destinations/tools` reports them (the central's own binaries). Caddy and Compose versions are declared in the CHANGELOG and the image labels, not here (they are not the central's binaries) |
| `GET /settings/general`, `PATCH /settings/general` | all read, admin writes | `{timezone}`; IANA check as setup; audited `settings.general`; no step-up (not on the specification's list) |
| `GET /openapi.json` | all signed-in | moved from `/openapi.json` (Resolved 14) |

"Recent copy" (Overview): a stack that belongs to an enabled round is listed when it has no
complete copy newer than its last planned run minus one hour (planned runs from
`schedule/times.py`); a stack in no enabled round is listed under `stacks_unscheduled`; a stack
never backed up shows "no copy yet". Missing stacks (stage 4) are left out. Refinements (review):
a planned time whose run is still running, or less than the scheduler's `STALL` (120 s) old
with no run row yet, is passed over; when a round has no planned time since its `active_since`
(enabled again, or its timing changed, and not run since), its stacks are judged against the
time before the newest one of its current times (lookback 15 days); a copy's time is stage 9's
bounded time (`retention_time`, or the snapshot time inside the operation's window, else the
operation's start), never later than the copy's arrival. `last_round` also carries
`schedule_deleted` (the round was deleted: no link to its page).

## Security headers and CSP

Current (stage 2): CSP `default-src 'self'; img-src 'self' data:; style-src 'self'; script-src
'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'`,
`nosniff`, `Referrer-Policy: no-referrer`, `X-Frame-Options: DENY`, COOP `same-origin`,
`Permissions-Policy: camera=(), microphone=(), geolocation=()`, `Cache-Control: no-store` on
`/api/`.

Stage 12:
- CSP gains explicit `connect-src 'self'`, `font-src 'self'`, `frame-src 'none'`,
  `worker-src 'none'`, `manifest-src 'self'`; nothing is relaxed. Vue's style bindings use the
  CSSOM, which `style-src 'self'` does not block; the UI walk's violation listener is the proof
  for the libraries in use (reka-ui, Tailwind output).
- `Cross-Origin-Resource-Policy: same-origin`; `Permissions-Policy` adds `payment=()`, `usb=()`.
- HSTS over HTTPS only (Resolved 17); `Server` header removed (Resolved 16).
- Not in phase 1: Trusted Types (`require-trusted-types-for 'script'`), because support in the
  libraries in use is not checked; listed under phase 3.
- Tests: every header on `/`, a static asset, `index.html` fallback, a 404, a 401, a 422, a 5xx
  (forced in a test app), `/healthz`, `/api/v1/health`; HSTS present with
  `X-Forwarded-Proto: https` from a trusted proxy and absent otherwise or from an untrusted
  peer; the 8081 app has `nosniff` and no `Server`; the e2e reads the headers through the real
  image.

## Security, other requirements (specification), one by one

| Requirement | State after stages 2–11 | Stage 12 |
| --- | --- | --- |
| Certificate verification cannot be turned off from the interface | Agent mTLS fixed; Portainer pinned/CA; destinations without an insecure flag | Resolved 15 and its test |
| Operation parameters accept only inventory names | Agent validation per operation (stages 4, 6, 10) | Go test table across every operation type: an unknown name, a path outside the inventory, an image not in the stack → refused before any Docker call; tagged in the security guide |
| Images minimal, signed, with a component list | Agent on scratch; central on slim; no SBOM; no signing | "Images" below; signing planned, not executed |
| Pinned dependencies and automatic update check | Exact pins in `uv.lock`, `package-lock.json`, `go.sum`; images by tag; no bot | "Dependencies" below |
| Automatic test for passwords and definitions in logs, alerts, API | Per stage | P17 |
| Security headers with a restrictive CSP | Built in stage 2 | Section above |

## Images

- **Central** (`python:3.13-slim`): base pinned by digest; pip, setuptools and wheel removed
  from the runtime stage (nothing installs at run time); restic and rclone copied from
  `restic/restic:0.20.0` and `rclone/rclone:1.76.1` pinned by digest; non-root 10001,
  `read_only`, `cap_drop: [ALL]`, `no-new-privileges` (already in `compose.yaml`).
- **Agent** (scratch): Go builder pinned to a patch release and digest (`GO_VERSION=1.27`
  floats today); Compose 5.8.0 and restic 0.20.0 sources pinned by digest.
- **Caddy**: official `caddy:2.11.9` by digest.
- **Labels**: OCI `org.opencontainers.image.version` (from `VERSION`), `.revision` (commit),
  `.title`; `.licenses` and `.source` are added when the licence and the public address exist.
- **Multi-arch**: `./dev images-release` builds `linux/amd64` and `linux/arm64` with buildx
  into OCI archives under `dist/` (git-ignored); nothing is pushed. `./dev images` stays
  single-arch for development and tags `:<VERSION>` and `:dev`.
- **SBOM**: `./dev sbom` writes one SPDX JSON per image and platform to `dist/sbom/`, produced
  by a pinned SBOM generator container (tool and version chosen and pinned at implementation;
  BuildKit's SBOM attestation into an OCI layout is the first candidate, a standalone scanner
  run on the archive the second). `./dev notices` writes `THIRD-PARTY-NOTICES.md` (component,
  version, licence, where) from the lock files rather than the SBOMs (`central/uv.lock`, the
  `go.mod` files, `web/package-lock.json`, the tool pins in `deploy/`; built 16 Dec, generator
  `tools/notices/notices.py`), so the file does not depend on an image build. It is committed
  and checked for staleness by `./dev test` (`central/tests/test_third_party_notices.py`) and
  `./dev notices-check`.
- **Vulnerability check**: `./dev audit` runs a Go vulnerability checker on `agent/` and
  `tools/recover/`, a Python one on the `uv.lock` export, `npm audit --omit=dev`, and an image
  scanner on the SBOMs (tools pinned at implementation). A finding of high or critical severity
  in a runtime dependency fails; dev-only dependencies warn.
- **Signing plan (not executed in phase 1)**. When the owner decides to publish: a release
  workflow triggered by a `v*` tag builds both architectures, pushes by digest, signs each
  digest keyless through the workflow's OIDC identity (Sigstore), attaches the SPDX SBOM and
  build provenance as attestations, publishes `ferryway-recover` binaries with a signed
  checksums file, and lists digests and tool versions in the release notes. The install guide
  then gets the verification command bound to the workflow identity. In phase 1 the workflow
  file `.github/workflows/release.yml` exists with `workflow_dispatch` only; its build, SBOM and
  checksum jobs run and keep artifacts in the run; its push and sign jobs run only when the
  repository variable `FERRYWAY_PUBLISH` is `true`, which is not set.

## Dependencies

- Pins: Python exact (`==` and `uv.lock`), npm exact versions and lock file, Go `go.sum` plus a
  `toolchain` line, every image by tag and digest (Dockerfiles, `compose.yaml`,
  `tests/e2e/compose.e2e.yaml`, `./dev` variables), GitHub Actions by commit SHA with the tag
  in a comment.
- Update check: `.github/dependabot.yml`, weekly, grouped per ecosystem: `uv` (central),
  `npm` (web), `gomod` (agent, tools/recover), `docker` (each Dockerfile directory),
  `github-actions`. To verify at implementation: whether the bot reads `ARG`-indirected `FROM`
  lines, the image references in Compose files, and the image variables in `./dev`. If not, those pins move to a
  never-built `deploy/pins/Dockerfile` with one literal `FROM` per toolchain image, which `./dev`
  reads, so the bot sees them.
- Frozen (Resolved 19): `restic/restic`, `rclone/rclone`, `portainer/portainer-ce`,
  `portainer/agent`, `docker` (dind 28.0.4 and CLI) and `docker/compose-bin` are `ignore`
  entries; a weekly CI job lists newer upstream versions of them as information only.
- CI: `.github/workflows/ci.yml` gains `./dev audit` (also weekly on schedule),
  `./dev py-test-data`, `./dev py-test-restic`, `./dev go-it`, and a nightly plus
  manual-dispatch job running `./dev acceptance` (the e2e is too long for every pull request).

## Versions

- `VERSION` holds `0.1.0-dev` during the stage, `0.1.0-rc.1` for the candidate tested by the
  full `./dev acceptance`, `0.1.0` when every P passes. The tag `v0.1.0` is created in the
  current private repository only.
- Central, agent and interface share the number (specification); the channel protocol keeps its
  own integer (currently 1) and changes only with an incompatible schema change. A release that
  bumps the protocol keeps the previous one accepted (stage 3).
- The CHANGELOG entry and the image labels declare the versions of restic, rclone, Compose and
  Caddy in the release; `GET /api/v1/about` and the Settings page show restic and rclone (specification: every release declares the
  versions it contains).
- Edge cases: PEP 440 has no `-dev`; `0.1.0-dev` maps to `0.1.0.dev0`. A version not matching
  `^\d+\.\d+\.\d+(-rc\.\d+|-dev)?$` is refused by `./dev set-version`.

## Public project: docs pass

Each file is checked against the code at the end of stage 12. Status legends ("Built",
"In progress", "Planned") are updated so that every phase 1 feature reads Built and only
phase 2/3 items read Planned; references to stage numbers leave the public docs (they stay in
`docs/dev/`).

| File | Content at phase 1 close | Check |
| --- | --- | --- |
| `README.md` | What Ferryway does, diagram, quick start from local images, status "0.1.0, phase 1: not for production data yet", docs index, licence line "licence to be published" | Links |
| `docs/install.md` | Requirements (Engine 28 minimum), ports, variables, setup, master key, nodes, destinations (per kind, local bind mount, FTPS default), schedules, upgrades (central first, version rule, pre-migration copies for both databases), backing up the central → recovery guide, troubleshooting | Commands run in S1 with invented values |
| `docs/manual/` | One page per topic, indexed by `docs/manual/README.md` (replaces the single `docs/manual.md`): every phase 1 page, Overview, Nodes, Stacks, Rounds, Activity, Restore, Destinations, Alerts, Users, Audit, Settings (verify key) | Each page section exists for each route |
| `docs/manual/recovery.md` | Stage 11 procedure, with and without the catalog, offline tool; `docs/recovery.md` is a pointer to it so older links keep working | Same steps as S8 and S9 |
| `docs/architecture.md`, `docs/security.md` | Marks updated; headers and CSP; verification rule; plain transports listed; image signing "planned before the first public release". Not linked from `README.md` and `docs/README.md` until the marks are updated | – |
| `docs/api.md` (new) | OpenAPI location, session, CSRF header, step-up header, error format | – |
| `CONTRIBUTING.md` | Dev workflow (`./dev`), tests and acceptance tags, invented values and the allow-list check, the existing rule on the other project's code, contributions not accepted until the contributor agreement exists | – |
| `SECURITY.md` | Private reporting through the repository's private advisory function, first response within 7 days, supported versions: the latest 0.x minor, what to include, no public issues | – |
| `CHANGELOG.md` | Keep-a-Changelog sections; `0.1.0` entry with features by area and tool versions | Heading matches `VERSION` |
| `THIRD-PARTY-NOTICES.md` | Generated by `./dev notices` from the lock files (Images) | Not stale (`test_third_party_notices.py`) |
| `LICENSE` | GNU AGPL v3, the official text from gnu.org (legal check done, owner decision of 15 Dec) | – |

Automated doc checks (Python tests, run by `./dev test`):
- Relative links and `#anchors` in every tracked Markdown file resolve.
- **Allow-list of example values** (Resolved 20): host names must be under `example`, `.test`,
  `.example`, `.invalid`, `localhost`, or in a list of documentation and upstream hosts
  (container registries, the tools' documentation sites, the Telegram Bot API host); IPv4 in
  192.0.2.0/24, 198.51.100.0/24, 203.0.113.0/24, 127.0.0.0/8, 0.0.0.0; IPv6 in 2001:db8::/32
  or `::1`; e-mail addresses only at `example.*` domains. Lock files, generated code, the vendored licence texts (`deploy/licenses/`) and
  `THIRD-PARTY-NOTICES.md` are
  skipped; Docker-assigned 172.16.0.0/12 addresses are accepted only in `spikes/**/out/` logs.
  Any other private address fails.
- No local or working-file names: tracked files must not reference paths outside the
  repository.

The working status file at the repository root (tracked today) is removed at the switch to
public. Documentation in Italian follows after phase 1 (the specification says English first,
then Italian).

## Web UI (en + it)

- **Overview** (`/`, every role, background polling every 30 s): five cards and one list, each
  with text and icon. Last round: name, outcome, end time, link to the round (stage 8); "no
  round has run yet" before the first. Stacks without a recent copy: name, node, date of the
  last complete copy or "no copy yet", link to the stack; a second, collapsed list of stacks
  in no enabled round. Unreachable nodes: name, since when. Destinations: used and free space
  or "not reported" (stage 5). Open alerts by severity with a link to `/alerts` (stage 7).
  Maintenance (stage 9): repositories to verify, not checked for 14 days, failed prunes, open
  unknown copies, with a link to the destinations page.
  Every card has an empty state that says what is fine ("every node is reachable"). Readable at
  phone width (one column).
- **Settings** (sections; observers see the read-only ones):
  - Language (exists, per user).
  - Installation: time zone (admin edits; the page says that existing rounds keep the zone
    they were created with, that it changes how times are displayed, and that retention days,
    weeks and months are counted in the new zone from the next cleanup, stage 9); agent address and
    port, read-only, with the explanation that agents check the host name against the
    certificate, so changing it means enrolling the nodes again (not offered in phase 1).
  - Nodes (admin): agent image and certificate lifetime, from `GET|PATCH /settings/nodes`
    (exists, API only so far; the PATCH keeps its step-up).
  - Master key (admin): verify, last verification date (see "Verify the master key").
  - Rounds (stage 8 card: nodes working at the same time, longest wait for a busy node).
  - Maintenance (stage 9 section: window, default retention, passes).
  - Catalog copy (admin, stage 11 panel, unchanged).
  - About: Ferryway version, protocol versions, restic and rclone versions, database kind.
  - Heartbeat: a sentence pointing to the rounds page (the URL is set per round, stage 8).
  - Telemetry: not shown in phase 1 (no telemetry code exists).
- **Nodes**: "agent outdated" and "development build" badges (Agent version); "update the
  central first" warning.
- **Stack page**: "last tested restore" shows "not available in this version" (phase 3).

## Web UI rules (specification "Interfaccia web", regole)

| Rule | Check |
| --- | --- |
| Live updates carry only event type and id; socket closed at logout and expiry | No socket in phase 1 (Resolved 1); test that 8080 has no WebSocket route |
| The browser keeps no secrets | Store-clearing Vitest tests per wizard; browser collector of P17 |
| Every delete or overwrite asks for the typed name | `components/nodes/TypedNameDialog.vue` (exists) moves to `components/` as the one shared dialog; a Vitest test lists the destructive actions (node revoke and delete, destination delete, missing stack delete, restore start in modes 1 and 3, "start the stack as it is" and remnant "forget" (stage 10), manual copy delete, unknown snapshot delete, a retention change that forgets kept copies and a forced prune (stage 9), round delete (stage 8, the round's name), channel delete, Portainer instance delete, close an unknown operation) and mounts each; a Python test checks that each matching route refuses a body without the typed name (field `name`, as stage 3's revoke and delete) |
| State read from text and icon, not colour only | A shared `StatusBadge` component (to create, generalising `NodeStatusBadge.vue`) renders icon and text; walk check of non-empty status text |
| Every error says what happened and what to do | Every `errors.*` value has at least two sentences in every catalog (Vitest); known server codes never fall back to the generic message (codes.json) |
| Light and dark theme; phone for status, wizards for large screens | Walk in both themes; phone-width check on the status pages |
| Original design | CONTRIBUTING rule; nothing to test |

## Tests (summary of new files)

- Python: `test_settings_general.py` (time zone change, audit, observer read-only), `tests/leak/registry.py`, `tests/leak/scanner.py`, `test_leak_phase1.py` (combined
  flow across stages 5–11 with the fakes of those stages, both databases), `test_headers.py`
  (extended), `test_versions.py`, `test_ui_codes.py` (codes.json fresh), `test_no_insecure_options.py`, `test_docs.py` (links, allow-list), `test_master_key_verify.py` (match, mismatch,
  malformed, rate limit, audit, reminder open and close with a controlled clock, restore sets
  the date), `test_overview.py` (recent-copy rule, unscheduled, missing stacks out, newest finished or skipped run, maintenance counts, observer),
  `test_agent_version.py` (older, equal, newer, `-dev`, protocol lower), PostgreSQL pre-migration
  export written and loadable at its revision (`./dev py-test-pg`).
- Go: inventory-name refusal table across operation types; version comparison helper.
- Web (Vitest): codes coverage, raw text, pseudo-locale render, format, typed-name list,
  two-sentence errors, store clearing, walk list equals router routes.
- E2E: `tests/e2e/phase1.py` (S1–S11), `web/e2e/phase1.spec.ts` (walk).
- `./dev acceptance`: `./dev lint`, `./dev test`, `./dev py-test-pg`, `./dev py-test-data`,
  `./dev py-test-restic`, `./dev go-it` and the stage 10 restore integration command,
  `./dev e2e` (stage 3, stage 4, phase 1 parts), `./dev e2e-ui`, `./dev audit`, notices check;
  then the P matrix.

## Integration points

- **Stage 2**: headers middleware, leak harness, setup `finish` sets the verification date.
- **Stage 3**: Hello handling calls the version rule; P1–P3 tags; Caddyfile `Server` removal.
- **Stage 4**: definition canaries; Portainer for S1 and S7; `nodes.agent_image` default.
- **Stage 5**: destination secrets as canaries; parameter tables checked by Resolved 15;
  `GET /destinations/tools` feeds `/about`; P8, P9 and the data part of P3 tagged.
- **Stage 6**: failure codes and step names into `codes.json`; service-container inspect
  collector; P4–P7 checks reused by S4.
- **Stage 7**: new event `master_key_check_due`; `agent_outdated` called; fake-server payload
  capture; `catalog.json` regenerated after the catalog change.
- **Stage 8 requirements** (met by its design): a due round dispatches backups node by node
  (P4, P11); skipped runs at startup with `round_skipped` and no success ping (P10);
  `CatalogCopier.notify_round_finished()` called (stage 11); run statuses and item reasons
  exported to `codes.json`; Overview reads the newest finished or skipped run and planned runs.
- **Stage 9 requirements** (met by its design): real-repository 8-month simulation tagged P14;
  manual copy delete behind the typed name and step-up; retention reasons and maintenance codes
  in `codes.json`; integrity alert; `maintenance.overview_counts(db)` for the Overview.
- **Stage 10**: standalone stop/start operations and the central orchestration merged before
  S6/S7; restore result codes in `codes.json`.
- **Stage 11**: catalog JSON as a collector; the portable format reused for the PostgreSQL
  pre-migration copy; the restored central's verification date; S8, S9.

## Phase 2 and 3

Phase 2 (specification): migration checks, pre-copy, switch-over, rollback, external networks
and macvlan, locally built images (export, import), reverse-proxy reminder, final confirmation,
and the 8 phase 2 acceptance tests.

Phase 3 (specification): automatic restore test (and the stack page's "last tested restore"),
secondary destinations with `restic copy`, automatic agent updates, OIDC sign-in, API tokens,
e-mail and Apprise channels, optional telemetry with its preview, browsing a copy; plus, from
this stage: live-update WebSocket, Trusted Types in the CSP, changing the agent address from
the interface, Italian documentation if not done earlier.

At the public switch (owner, no phase): licence file, contributor agreement, registry and
signing (the plan above), repository visibility.

## Open technical points

1. SBOM generator, image scanner and vulnerability checkers: tools and versions pinned at
   implementation; whether BuildKit's SBOM attestation can be kept in an OCI archive without a
   registry is to be checked.
2. The update bot's handling of `ARG`-indirected `FROM` lines, of Compose image references and
   of `./dev` variables (see "Dependencies").
3. Building the arm64 central image under emulation: duration and wheel availability of
   `argon2-cffi`, `cryptography` and `psycopg[binary]` to be checked.
4. Whether reka-ui or another library inserts inline `<style>` elements in some dialog; the
   violation listener will show it, and the fix is in the component, not in the CSP.
5. S4's engine restart relies on the dind container keeping `/var/lib/docker` across a
   restart (anonymous volume); to be confirmed when the scenario is written.
6. A real host reboot and power loss stay untested (stage 6 open point 2); S4 is the closest
   stand-in.
