# Stage 5 design – destinations, rclone processes, repositories, data permission

Contract for stage 5. Behaviour source: specification sections "Percorso dei dati e cifratura",
"Modello dei dati" (Destinazione, Repository), "Centrale" (moduli, avvio, azioni con 2FA),
"Interfaccia web" (pagina Destinazioni), "Sicurezza", "Conservazione, integrità e test di
ripristino" (who prunes and checks). Owner decisions used here: backups pass through the central,
which alone writes to destinations (1 Dec); nodes cannot delete (append-only, 1 Dec); one
repository per stack and pruning only by the central (4 Dec); internal proxy Caddy and one
`rclone serve restic` per destination inside the central (10 Dec); a node reaches a repository
only with an operation in progress assigned to it on that repository, read-only for restore
(10 Dec); second destination in phase 3 (10 Dec); restic 0.20.0 and rclone 1.76.1 (10 Dec).
Evidence: `spikes/stage5/REPORT.md` (checks D1–D4, cited below as D1…D4) and
`spikes/stage0/REPORT.md` (C1, C2, C4, E2, E4). Stage 3 contracts (Caddy identity headers,
proxy secret, internal port 8081) are unchanged.

In: destination model and API, the add-destination test, free space, rclone process
supervision, the Caddy data route, the per-request permission endpoint and data grants,
repository model and creation, the central's maintenance primitives (open, forget by IDs,
prune, check, unlock), Destinations page, central image with restic and rclone.
Out: the backup and restore operations themselves and the service container (next stages: they
create the grants defined here), retention scheduling and the maintenance window, the catalog
copy, secondary destinations and `restic copy` (phase 3), alerts (stage 7 hooks only).

## Resolved decisions (10 Dec)

The owner's answers to the questions of the first draft, and points settled from the
specification. The sections below follow them.

1. **Several destinations, one per stack (owner).** Phase 1 lets the admin register several
   destinations. Each stack uses exactly one of them: its repository lives there and nowhere
   else. The choice is made per stack.
2. **Second destination in phase 3 (owner).** The automatic copy of a stack to a second
   destination (`restic copy`, role `secondary`) is phase 3. Phase 1 refuses `secondary`.
3. **Step-up also to add a destination (owner).** Adding a destination asks for the 2FA code
   again, like changing or deleting one: the form carries credentials.
4. **FTPS by default, plain FTP only with an explicit warning (specification: prefer FTPS,
   secure defaults).** The FTP form starts on explicit FTPS (`tls=explicit`). Choosing plain FTP
   (`tls=none`) shows an explicit warning in the UI that the password and the data travel in
   clear.

## Resolved during implementation (10 Dec)

Technical points settled while building stage 5; the sections below are updated to match.

5. **No test-only grant route.** The `FERRYWAY_TEST_GRANTS` endpoint of the first draft is not
   built (no test backdoor in production code). Tests insert real operation rows in progress and
   create grants with the production function `destinations.grants.create`, exactly as the
   backup stage will. P8, P9 and the data part of P3 are closed by `./dev py-test-data`: the
   node's restic goes through Caddy (the deploy Caddyfile, only paths and port rewritten),
   `forward_auth` to the real permission endpoint, and append-only rclone; no Docker image is
   built (binaries copied out of the pinned images). Since 11 Dec `./dev e2e`
   (`tests/e2e/backup.py`) repeats them with real backups, in the built images.
6. **The stack's destination is a table of its own** (`stack_destinations`, stack id as primary
   key): adding a foreign key to `stacks` would rebuild that table on SQLite (see 0003).
7. **A stack with a repository does not change destination** (409 `stack_has_repository`): its
   copies live there. Moving copies between destinations is phase 3 (`restic copy`).
   *Replaced by the owner decision of 11 Dec* (`destination-change-design.md`): a stack whose
   repository holds no live copy changes with a plain `PUT`; with copies the administrator
   chooses each time to keep them on the old destination (`keep_copies`) or to move them
   (`POST /stacks/{id}/destination/move`, an operation). The code `stack_has_repository` is
   gone; `stack_has_copies` asks for the choice.
8. **Delete** (owner decision of 11 Dec, `destination-change-design.md`) is refused while a
   copy or an unknown snapshot is still linked to one of its repositories (409
   `destination_has_copies`), while stacks use it (409 `destination_has_stacks`), or while work
   uses it (`_not_busy`: a move from or to it, a backup, a restore, maintenance). Its emptied
   repositories are removed with it. `destination_has_repositories` is still the refusal of a
   folder or connection edit while repositories live under it. **The root folder** (and every
   parameter that is part of the repositories' path, point 21) cannot change while
   repositories live under it. The kind never changes (delete and add again).
9. **Permission check without a cache.** Every request reads certificate, node, destination and
   grant from the database (one indexed query each; D2 counted 25 requests for 200 MB). It also
   requires the operation to be `sent`, `running` or `unknown` (`pending` is refused), so a grant
   whose ending was missed is still refused. Grants end in `operations.store.transition` (final
   states except `unknown`), in `nodes.management.revoke` (with an audit entry
   `data_grant.end_revoked` per grant) and by the one-minute housekeeping (`expired`).
10. **Grants against maintenance.** One in-memory lock per repository (single instance):
    `grants.granting(repository_id)` must wrap grant creation and its commit; `repositories.
    maintenance(...)` refuses while an operation that was granted the repository is still in
    progress or "outcome unknown" (point 23) and blocks new grants while it runs.
11. **SFTP host key.** The test pins the key with `lsf DEST:` (the login folder) and returns the
    key and its SHA-256 fingerprint; saving needs `params.host_keys` (422 `host_key_required`
    otherwise), which the form fills only after the administrator ticks "I checked the
    fingerprint". The edit form shows the pinned fingerprint; re-pinning means a new test of a
    new form.
12. **Edit form.** Stored secrets are never sent back to the browser, so the edit form has no
    form-level test; saving runs the test on the server with the stored secrets merged
    (422 `test_failed`), except when host, port, endpoint or TLS change: then the secrets must
    be typed again (point 22). The list's "Test" button tests the saved settings.
13. **Test messages** (the last rclone error line, secrets replaced by `***`) are shown to
    administrators only: for observers the API sends `last_error` as null, the stored test
    result without step messages and a repository's `last_check_result` as `{ok}` only.
    Everything else in the UI comes from message keys.
14. **Tool versions** are served at `GET /api/v1/destinations/tools` (there is no settings
    "about" endpoint yet).
15. **Settings** (environment): `FERRYWAY_RCLONE_PROGRAM` (`/usr/local/bin/rclone`),
    `FERRYWAY_RESTIC_PROGRAM` (`/usr/bin/restic`), `FERRYWAY_RCLONE_SOCKET_DIR`
    (`/run/ferryway/rclone`, keep it short: a socket path is limited to 107 bytes),
    `FERRYWAY_RESTIC_CACHE_DIR` (`/cache/restic`). A missing program makes the destination
    `failing`, never a startup error.
16. **Caddy.** No `handle /repo/*` fallback next to the data route (handle sorting could put
    it first); a `/repo/...` path that is not routed answers 404 from the catch-all. Caddy
    enables strict SNI checks with client authentication: agents must connect by the agent host
    name (a request by IP without SNI answered 421 in the integration test).
17. **Obscuring** is implemented in Python and checked both ways against rclone 1.76.1
    (`rclone obscure` → our reveal in the unit test; our obscure → `rclone reveal` in the
    integration test).
18. **Timeouts and certificates.** The test's 60 s limit applies to each rclone command, not to
    a whole step (the FTPS write step runs up to 20 commands). Data requests with a `pending`
    certificate (a renewal not confirmed yet by the agent's next Hello) are refused: only the
    `active` certificate counts.
19. **Grant binding.** `grants.create` refuses (`grant_mismatch`) an operation whose stack is
    not the repository's stack; a `write` grant for anything but a `backup` (`grants.WRITE_TYPES`)
    or for a node that is not the stack's node; a `read` grant for a `backup` or for a type
    that never uses a repository (`inventory`, `definition.read`, `stack.size`). A read grant
    may go to another node (migration target, restore test node). It also refuses a repository
    that is neither `ready` nor `check_failed` (`repository_not_ready`): a failed check marks
    the repository "to verify" and backups continue (specification, integrity check).
20. **A known repository is never initialised again.** `ensure_repository` runs `init` only
    for a row without `restic_id`. A row with one whose path answers "missing" (an unmounted
    share, a moved folder, another server) or opens a repository with another id becomes
    `missing`, keeps its stored id and gets the message in `last_check_result.ensure`; the
    backup stage's preparation then fails instead of writing into a fresh empty repository.
    `check_failed` stays when the repository opens: only a passing check clears it. Making a
    lost repository anew is an explicit admin action of a later stage.
21. **Destination changes with repositories.** The root folder and the parameters that are
    part of every repository's path (`path`, `share`, `bucket`) are frozen (409
    `destination_has_repositories`). A change of `host`, `port`, `user`, `domain`, `endpoint`,
    `region` or `provider` is saved only when, after the test, the oldest initialised
    repository still opens with the new settings and has its stored id (one restic call; 409
    `repositories_not_found` otherwise, nothing saved). One repository is enough to show that
    the place is the same; point 20 covers the rest at the next backup.
22. **Secrets are not replayed.** When `host`, `port`, `endpoint` or `tls` change, the stored
    secrets are not reused: the request must carry them again (422 `secrets_required`), so a
    password never goes to another server or over plain FTP without the admin typing it.
23. **Maintenance and "outcome unknown".** `repositories.maintenance` is refused while any
    operation that was granted the repository is `sent`, `running` or `unknown`, whatever its
    grant (expired, or ended by a revocation): the block stays until the agent reports or an
    administrator closes the operation (specification, delivery of operations).
24. **No key files from nodes.** A write grant allows POST only under `data/`, `index/`,
    `snapshots/` and `locks/`: a backup never writes `keys/` (only `init` and `key add` do).
25. **`local` paths** may not overlap the central's own folders in either direction (data
    folder with database and keys, rclone socket folder, restic cache, the master key file):
    422 `path_reserved`, also for the form test.
26. **Plain transports are flagged.** Besides `plain_ftp`, an S3 `http://` endpoint gives the
    warning `plain_s3` (list badge and form alert): keys and data travel in clear.
27. **rclone supervision details.** No answer on the socket within 30 s kills the process
    group and counts as down (restart with backoff, `failing` after 5 minutes). Log lines over
    1 MiB are dropped, the stream keeps draining. A stop racing a start kills the child. Free
    space is read at the first housekeeping round (one minute after startup), then every 6 h;
    a failed `about` keeps the last values ("not reported" clears them).

## Topology

```
agent/service container --mTLS--> Caddy :8443
    /repo/<destination-uuid>/<repository-uuid>/<restic REST path>
        1. forward_auth -> app internal :8081  GET /agent/v1/data-authz   (every request)
        2. uri strip_prefix /repo/<destination-uuid>
        3. reverse_proxy unix//run/ferryway/rclone/<destination-uuid>.sock  (flush_interval -1)
                              |
              app container: rclone serve restic --append-only (one per destination, uid 10001)
                              |  DEST:<root>/repos      (credentials only in the process env)
                              v
                         destination
app (central) maintenance: restic -r rclone:DEST:<root>/repos/<repository-uuid>
                           (restic spawns "rclone serve restic --stdio": no socket, full access)
```

- rclone runs inside the app container as child processes of the app (specification: the
  application runs the rclone and restic processes). Caddy reaches them only through unix sockets on a
  volume shared by app and caddy (`rclone-sockets`, mounted at `/run/ferryway/rclone` in both,
  same uid 10001 as in stage 3). rclone creates the socket `srwxr-xr-x`, owner 10001; D2
  shows that uid 10002 cannot connect while uid 10001 can. No TCP port is opened.
- The node-facing rclone serves `<root>/repos` only; the catalog (later stage) lives at
  `<root>/catalog` and is unreachable from the node route, also with `..`, `%2e%2e` or `..%2f`
  sent straight to rclone (D3) and through Caddy (D2).
- Caddy needs no reload for a new destination: the upstream address is a placeholder,
  `unix//run/ferryway/rclone/{re.repo.1}.sock` (D2, Caddy 2.11.9). A destination whose rclone is
  down answers 502 (D2).

## Destination model

`Destination`: id (uuid7), name (unique, 1–64 chars), kind (`local` | `smb` | `sftp` | `ftp` |
`s3`), role (`primary`; `secondary` refused with 422 until phase 3; several primary destinations
may exist, and each stack uses exactly one), params (JSON, plain),
secrets (JSON, encrypted with AES-256-GCM, AAD table/column/row as in stage 2; never returned by
the API, never logged), root (path inside the remote, default `ferryway`), enabled,
status (`ok` | `failing` | `disabled`), status_since, last_error (safe text), last_test_at, last_test_result (JSON of step results, no
secrets), space_total, space_used, space_free (bytes, nullable), space_at, created_at,
updated_at.

Each destination becomes one rclone remote named `DEST`, built from the database at process start
and passed only as environment variables `RCLONE_CONFIG_DEST_<OPTION>` together with
`--config ""` (no config file read or written, no notice; D1) or `RCLONE_CONFIG=notfound` for
restic-spawned rclone (D3). Connection strings (`:smb,pass=…:`) are not used: they put the
password in the process command line, readable by any local user (D1).

| kind | params (plain) | secrets | rclone env (`RCLONE_CONFIG_DEST_*`) | remote path | Tested |
| --- | --- | --- | --- | --- | --- |
| `local` | path (absolute, inside the central container; an NFS share is mounted on the host and bound in) | – | `TYPE=local` | `<path>/<root>` | D1 (local path; NFS itself not tested) |
| `smb` | host, port (445), user, domain (opt), share | password | `TYPE=smb HOST PORT USER DOMAIN PASS` | `<share>/<root>` | D1, Samba 4.21.9 |
| `sftp` | host, port (22), user, host_keys (pinned, see below) | password or private key (PEM) | `TYPE=sftp HOST PORT USER PASS` or `KEY_PEM`, `HOST_KEYS`, `SHELL_TYPE=none` | `<root>` (relative to the login dir) or absolute | D1, OpenSSH 10.3 |
| `ftp` | host, port (21 / 990), user, tls (`explicit` default, `implicit`, `none` with a warning), ca_pem (opt), tls12_only (bool) | password | `TYPE=ftp HOST PORT USER PASS EXPLICIT_TLS` or `TLS`, `DISABLE_TLS13` | `<root>` | D1, D1b, vsftpd 3.0.5 |
| `s3` | provider (`Minio`, `Other` for Garage, or a listed cloud provider), endpoint, region, bucket, force_path_style, ca_pem (opt) | access_key_id, secret_access_key | `TYPE=s3 PROVIDER ENDPOINT REGION ACCESS_KEY_ID SECRET_ACCESS_KEY FORCE_PATH_STYLE` | `<bucket>/<root>` | D1, Garage 2.6.0, MinIO fork (see REPORT) |

Rules (each from a D1 result):

- Passwords of `smb`, `sftp` and `ftp` must be given to rclone in obscured form; a clear value is
  refused ("input too short when revealing password - is it obscured?"). The central obscures at
  process start, in Python (same algorithm as `rclone obscure`, checked against `rclone reveal`
  in a unit test with a fixed vector); obscured values are never stored. Obscuring is reversible
  (`rclone reveal`) and is not protection: the protection is that only uid 10001 and root can
  read `/proc/<pid>/environ` (mode 0400, owner of the process). S3 secrets are passed as is.
  Any character works through the environment (`,` `:` `"` `$` and spaces tested).
- SFTP: rclone accepts any host key by default (notice only). Ferryway always sets `HOST_KEYS`.
  A wrong pinned key is refused ("host key mismatch"). The key is learned once in the add flow:
  the test runs rclone with `--sftp-pin-host-key` and a throwaway config file on the container's
  tmpfs (0600, deleted at once); rclone writes `host_keys` there only after a successful login
  (D1). The UI shows the SHA-256 fingerprint and asks the admin to confirm it before saving.
  `SHELL_TYPE=none`: rclone runs no remote shell commands, and `about` still works (D1).
- FTP: explicit FTPS is the default. Plain FTP is allowed only with an explicit warning in the
  UI (the specification prefers FTPS and secure defaults; the password and the data travel in
  clear). FTPS verifies the server certificate; a private CA is given as `ca_pem`,
  written to `/run/ferryway/rclone/<destination-uuid>.ca.pem` and passed as `RCLONE_CA_CERT`
  (the ftp backend honours `--ca-cert` and checks the host name; D1). vsftpd 3.0.5 with
  TLS 1.3 loses 4 MB uploads at random ("426 Failure reading network stream", 6 and 9 of 10 in two runs; D1b), and
  with its default cipher list refuses TLS 1.2 from rclone. `tls12_only` sets `DISABLE_TLS13`;
  the add test uploads 5 files of 4 MiB so the failure shows up before the destination is saved.
  A file name starting with a dot is hidden by vsftpd's listing and breaks rclone's upload check,
  so probe names never start with a dot (D1).
- `ca_pem` for `s3` uses the same file. Whether `--ca-cert` replaces or extends the system roots
  was not checked: set it only for private CAs (open question).
- Role: phase 1 accepts only `primary` (the automatic copy to a second destination is phase 3,
  owner decision of 10 Dec). Several destinations may be registered; each stack uses exactly one
  (owner decision of 10 Dec): the stack stores its `destination_id`, and its one repository is
  on that destination.

## Add-destination test

`POST /api/v1/destinations/test` (admin) with the full form, or `POST /destinations/{id}/test`
for a saved one. Runs one-shot rclone processes with the same environment as the long-lived
one; timeout 60 s per rclone command (point 18); returns the list of steps with `ok`, duration and a safe message
(rclone's last error line with the host and user kept and nothing else). Steps:

1. `sftp` only: host key (pin flow above), unless `host_keys` is already set.
2. `lsf DEST:<root>` (connect, credentials). A missing root is fine.
3. Write `DEST:<root>/ferryway-probe-<random hex>` with `rcat` (FTPS: 5 × 4 MiB; others 64 KiB),
   read it back and compare, `deletefile`, `lsf` again to confirm it is gone (the specification asks
   for a write, read and delete of a test file; D1 does exactly this per backend,
   3.7–5.9 s each).
4. `about DEST:<root> --json`: free space, or "not reported" (in D1 local, SMB and SFTP reported
   it; FTP, Garage and the MinIO fork answered "doesn't support about").
5. Look for `<root>/repos/` and `<root>/catalog/`: if present, the answer says the folder already
   holds Ferryway data (rebuild case, or another installation): shown as a warning.

`POST /api/v1/destinations` and `PATCH` run the same test and save only when steps 1–4 pass.

## rclone process supervision

Module `destinations/supervisor.py`, one `RcloneProcess` per enabled destination.

- Command: `rclone --config "" serve restic --append-only --addr unix:///run/ferryway/rclone/<id>.sock --use-json-log -v DEST:<remote path>/repos`
  (default `--cache-objects`, see D4 under maintenance), environment: `PATH`, `HOME=/tmp`,
  the `RCLONE_CONFIG_DEST_*` values, `RCLONE_CA_CERT` when needed. Nothing else from the app's
  environment is inherited.
- Start: at central startup step 3 of the specification (start the rclone processes), before the
  agent port is useful; on destination create/enable. Before every start the supervisor removes
  `<id>.sock` if it exists: after a SIGKILL or a crash the file stays and the new rclone exits
  with "bind: address already in use" (D2). A graceful stop (SIGTERM) removes it.
- Ready when an HTTP request over the socket gets any answer (`HEAD /<random>/config` answers 404;
  D2). Readiness sets the status `ok` and clears `last_error`, unless a test result was stored
  since the probe started (`POST /destinations/{id}/test` stores it under the supervisor's state
  lock and counts it): a readiness never erases a newer test result.
  No answer within 30 s: killed and counted as down (point 27).
  Restart on exit with backoff 1 s → 60 s (full jitter), reset after 60 s up; status
  `failing` and the alert hook (stage 7 TODO) after 5 minutes down.
- Logs: rclone stderr lines go to the central log under `rclone.<destination-name>`; they contain
  object paths and server errors, never the environment.
- Changing a destination (credentials, host, root) needs a restart, and a restart fails every
  backup in flight on it: D2 killed rclone during an upload and started it again about 8 s later,
  three times; restic retried the 502 answers, but a file it had been writing already existed on
  the destination, append-only refused the retry ("file already exists", 403) and restic stopped
  with a fatal error, 3 of 3. The repository stayed consistent (`check --read-data`; the
  leftover packs show as "additional files", removed by prune). So a `PATCH` or
  disable on a destination with active data grants is refused with 409 `destination_in_use`
  (the UI says which operations), and an rclone crash during a backup makes that backup fail
  (the agent restarts the stack as usual). Delete: only when no copy is linked
  to its repositories (409 `destination_has_copies`, emptied repositories go with it), no stack
  uses it and no work uses it (point 8), admin + step-up + typed name.
- Shutdown: SIGTERM to every rclone, wait 10 s, then SIGKILL.

## Caddy route (deploy/central/Caddyfile)

Replaces `handle /repo/* { respond 403 }` inside `handle @certified`, as tested in
`spikes/stage5/proxy/Caddyfile` (D2):

```
@repo path_regexp repo ^/repo/([0-9a-f-]+)/[0-9a-f-]+/
handle @repo {
	route {
		forward_auth {$FERRYWAY_AGENT_UPSTREAM:app:8081} {
			uri /agent/v1/data-authz
			header_up X-Ferryway-Proxy-Auth {file./etc/ferryway/agent-endpoint/proxy.secret}
			header_up X-Ferryway-Client-Verified 1
			header_up X-Ferryway-Client-Fingerprint {http.request.tls.client.fingerprint}
			header_up X-Ferryway-Original-Method {method}
			header_up X-Ferryway-Original-Uri {http.request.orig_uri}
		}
		uri strip_prefix /repo/{re.repo.1}
		reverse_proxy unix//run/ferryway/rclone/{re.repo.1}.sock {
			flush_interval -1
		}
	}
}
```

- Brace quantifiers (`{8}`) are placeholders in a Caddyfile and silently break the regexp; the
  segment is limited to hex digits and dashes and the permission endpoint checks the exact shape.
- `handle` sorts before `route`: the data route is its own `handle @repo` with an explicit
  `route` inside, or the catch-all `handle { respond 404 }` wins (D2).
- Cost of the route: 200 MB of random data, restic straight to rclone over TCP against restic
  through Caddy (mutual TLS, forward_auth, unix socket): 2.3 s against 3.3 s in the logged run
  (earlier runs 2.5/3.8, 3.9/5.6 and 10.7/9.1 s), 25 permission calls (D2; same host, not a benchmark; stage 0 C2 found
  11–25 % for Caddy).
- `request_header -X-Ferryway-*` (stage 3) drops forged identity, URI and secret headers
  (D2). `{http.request.orig_uri}` is the raw URI as sent: Caddy cleans the path for matching
  (`/repo/A/../B/…` still matched `@repo`), so the endpoint must judge the raw value (D2).

## Permission endpoint and data grants

`GET /agent/v1/data-authz` on the internal port only, proxy secret required (stage 3). Answer
204 or 403, empty body; the reason goes to a debug log line. Checks, in order (the
specification's five checks, plus shape and method):

1. Proxy secret, `X-Ferryway-Client-Verified: 1`.
2. Fingerprint → `Certificate` active and not expired → `Node` active, not revoked.
3. Raw URI parses as `^/repo/<uuid>/<uuid>/(config|(data|keys|locks|snapshots|index)/(<64 hex>)?)$`:
   no query string (refuses `?create=true`: nodes never create repositories), no `%`, no `..`,
   no `//` (D2 tried each: all 403).
4. An active `DataGrant` for (node, repository) whose repository is on that destination, with
   `now < expires_at`. The grant exists only while an operation assigned to that node runs on
   that repository: this is the owner decision of 10 Dec, and it implies "the stack belongs to
   the node" and "the path is inside that stack's repository".
5. Method by grant mode: `write` (backup) = GET, HEAD, POST of a named file under `data/`,
   `index/`, `snapshots/` or `locks/`, and DELETE on `locks/<id>` only; POST never on
   `config`, `keys/` or a bare type folder (point 24). `read` (restore) = GET, HEAD only, so the node
   runs `restic --no-lock` (E4, D2: a locked restore is refused, `--no-lock` works, backup
   refused).

Append-only rclone is the second layer: even with a write grant, a POST over an existing file
and any non-lock DELETE answer 403 (D2, C1). P8 holds on both layers.

`DataGrant`: id, operation_id, node_id, repository_id, mode (`write` | `read`), created_at,
expires_at, ended_at, end_reason (`finished` | `cancelled` | `revoked` | `expired`). Created by
the stage that sends the operation, in the same transaction that marks it `sent`; `expires_at` =
operation deadline + 10 min. Ended when the operation's result arrives, on cancel, and at once
for every grant of a node that is revoked (P3: the next data request gets 403; in D2 the backup
stopped with "unable to save snapshot … 403" once its in-flight uploads were refused). An operation in "outcome unknown" keeps its grant until
`expires_at`, so an agent that lost the channel can finish the upload; after that the node is
refused. The endpoint keeps no cache: each request reads the grant from the database (point
9); D2 counted 25 permission calls for a 200 MB backup.

When a grant ends during a backup, restic stops at the next request and leaves its lock (it may
not delete it any more; D2). The central removes such locks (`unlock --remove-all`) only when
no grant and no maintenance is active on that repository (specification, backup errors: leftover lock).

## Repository model and creation

`Repository`: id (uuid7), stack_id, destination_id, path (`repos/<id>`, relative to the
destination root), status (`ready` | `missing` | `password_mismatch` | `unreachable` |
`check_failed`), restic_id (from `cat config`), chunker_polynomial, repo_version, created_at,
last_check_at, last_check_result. Unique (stack_id, destination_id). The password is never
stored: HKDF label `ferryway/v1/repo-password/<repository-uuid>` (stage 2), passed to restic as
`RESTIC_PASSWORD` in the child environment only. Any string works as a restic password (D3).

Layout on a destination root: `repos/<repository-uuid>/` (one per stack; the UUID, not the stack
name, so the destination learns nothing about stacks) and, later, `catalog/`.

`ensure_repository(stack, destination)` (idempotent, run by the central, never by a node):

1. `restic -r rclone:DEST:<remote>/repos/<id> cat config --json`, exit codes from restic 0.20.0
   (D3; documented since 0.17.0/0.17.1): 0 → `ready` (also the rebuild case: an existing
   repository opens with the derived password; `check_failed` is kept), but `missing` when the
   row already has another `restic_id`; 10 → step 2 for a row never initialised, `missing`
   for one that was (point 20); 12 → `password_mismatch` (alert, never re-initialised);
   others → `unreachable`.
2. `restic init` with default chunker parameters. A second `init` on an existing repository is
   refused (exit 1, "config file already exists") and leaves it untouched (D3), so a race cannot
   overwrite data.
3. Store restic_id, polynomial, version (2).

Phase 3 note (D3): a secondary repository created with `init --from-repo <primary>
--copy-chunker-params` gets the primary's polynomial; after `restic copy`, a backup of the same
data straight into it added 0 bytes, against 60 MB for a secondary with its own parameters. So
the primary needs nothing special now; secondaries must be created that way so that one can be
promoted (specification: the secondary becomes the primary when a destination is lost) without a full upload.

Stage 5 exposes `POST /api/v1/repositories {stack_id}` (admin) for tests and for "create now";
the backup stage calls `ensure_repository` in its preparation step.

## Free space

`rclone about --json` with a one-shot process: after each successful test, at the first
housekeeping round after startup and then every 6 h, and in a backup's preparation step; a
failed read keeps the last values (point 27). Stored on the destination; `null` when not reported (FTP and S3 in D1). The
"destination almost full" alert (stage 7) uses free < 10 % or < 5 GiB, only when reported.

## Maintenance access (central)

- Always `restic -r rclone:DEST:<remote>/repos/<id>` with `-o rclone.program=/usr/local/bin/rclone`
  and the destination's environment: restic spawns `rclone serve restic --stdio` per command, with
  full access and no listening socket; the env config reaches the spawned rclone (D3, init on
  every kind). `RESTIC_CACHE_DIR` on the cache volume (specification: second volume).
- Primitives (functions, used by later stages): `snapshots`, `forget <id>…` (explicit IDs only,
  never a policy), `prune`, `check --read-data-subset=<n>/8`, `unlock --remove-all`. All tested
  on a repository written by a node through the append-only route (D4).
- They run only while the central's repository lock is free (no operation that was granted the
  repository still in progress or "outcome unknown", point 23);
  restic's own locks are the second layer. D4, while a node backup held its (shared) lock:
  `prune`, `forget` and `check` exit 11 at once ("repository is already locked"; `check` takes an
  exclusive lock in 0.20.0), `snapshots` works; `prune --retry-lock 5m` waited for the backup and
  then ran (77–78 s). The central does not rely on `--retry-lock`: it schedules around grants, and
  treats exit 11 as "busy, retry in the next window".
- A central command killed mid-way leaves an exclusive lock; a node backup then exits 11 (D4).
  The central removes its own stale locks with `unlock --remove-all` when it next holds the
  repository lock. A node with a write grant can delete any lock file (append-only allows lock
  deletes, C4/D4); without a grant it cannot (D4). Hence the rule: never a grant and maintenance
  on the same repository at the same time.
- The node-facing rclone keeps its default object cache (`--cache-objects`): after the central
  removed snapshots and packs and rewrote the index through its own rclone process, a node backup
  through the long-lived serve process succeeded and `check` was clean (D4, local backend).

## API (all under `/api/v1`, observers read, admins write)

| Method and path | Notes |
| --- | --- |
| `GET /destinations`, `GET /destinations/{id}` | params, `has_secret` flags, status, space, last test; never secrets |
| `POST /destinations/test` | admin; form not saved; step results |
| `POST /destinations` | admin + step-up (owner decision of 10 Dec); test must pass |
| `PATCH /destinations/{id}` | admin + step-up (specification); secrets write-only (omitted = unchanged, but 422 `secrets_required` when host, port, endpoint or TLS change); test again; 409 while in use; folder frozen and connection changes verified with repositories (points 21, 22) |
| `DELETE /destinations/{id}` | admin + step-up + typed name; 409 with repositories |
| `POST /destinations/{id}/test` | admin |
| `GET /repositories?destination_id=&stack_id=` | status, last check |
| `POST /repositories` | admin; `ensure_repository` |
| `GET /stacks/{id}/destination`, `PUT /stacks/{id}/destination` | the stack's one destination, its live copies there, copies kept elsewhere, the change in progress; `PUT` admin, 409 `stack_has_copies` without `keep_copies`, 409 `restore_in_progress` while a restore of the stack is open (destination change design) |
| `POST /stacks/{id}/destination/move` | admin + step-up + stack name: move the stack and its copies (destination change design) |
| `POST /stacks/{id}/old-copies/delete` | admin + step-up + stack name: delete every copy of the stack on an old destination (destination change design, owner decision of 15 Dec) |
| `GET /destinations/tools` | rclone and restic versions |

Audit: `destination.create|update|delete|test`, `repository.create`, `stack.destination`,
`data_grant.end_revoked` (stack, node, operation ids only).

## Web UI

Destinations page (en + it): list with kind, root, status (text + icon), free space or "not
reported", repositories count, last test. Add/edit form per kind (only that kind's fields;
secret fields write-only with "unchanged" placeholder); "Test" button showing each step; SFTP
fingerprint confirmation; FTP form on explicit FTPS by default, plain FTP only with an explicit
warning (password and data in clear); "TLS 1.2 only" under advanced FTPS
options with the reason; warning when the folder already holds Ferryway data. Add and edit ask
for step-up; delete with typed name + step-up. The stack settings pick the stack's one
destination. Repositories tab: stack, path, status. Observers see everything except the forms.

## Central image and deploy

- `deploy/central/Dockerfile`: `COPY --from=restic/restic:0.20.0 /usr/bin/restic` and
  `COPY --from=rclone/rclone:1.76.1 /usr/local/bin/rclone` (pinned images; the binaries' paths
  are those of the D-checks), versions served at `GET /api/v1/destinations/tools` (point 14).
- `compose.yaml`: volume `rclone-sockets` (app and caddy), volume `restic-cache` (app);
  `local` destinations need a bind mount added by the operator (documented, example path
  `/srv/ferryway-backup`).
- Caddyfile: the route above.

## Tests

- Python unit (`./dev py-test`, `./dev py-test-pg`): obscuring (rclone vector), validation and
  environment names per kind, safe error messages, path shape and method table
  (`test_destinations_units.py`); destination API with fake rclone and restic programs (step-up
  on add, edit and delete, `secondary` refused, failed test saves nothing, write-only secrets,
  SFTP host key confirmation, FTPS default and plain FTP warning, roles, repositories and
  exit-code mapping, stack destination rules, supervisor restart after SIGKILL with the stale
  socket, leak test of every planted credential in logs, audit, API answers and the database)
  (`test_destinations_api.py`); permission endpoint with real rows (each check, path tricks,
  method per mode, other node's repository, unknown outcome until expiry, revocation through
  the API, maintenance exclusion) (`test_destinations_authz.py`).
- Integration with the real programs (`./dev py-test-data`, `test_data_path.py`): local
  destination test and creation, repository creation, maintenance primitives, supervisor
  restart; the full route through Caddy with restic as the node: P8, P9, P3 data part, no
  operation no access, restore read-only with `--no-lock`; an SFTP destination against a real
  OpenSSH server (container and network `fw-data-*`, removed afterwards): host key pinning,
  wrong password and wrong key refused, free space with `shell_type=none`, repository creation,
  key authentication with `key_pem`.
- Not covered yet: SMB, FTP and S3 against real servers through Ferryway (D1 covered them for
  rclone itself). The containerised e2e run covers local and SFTP destinations (11 Dec).

## Open questions

Owner (each with the default in force):

1. A destination whose repositories belong only to removed stacks cannot be deleted: no API
   removes repository rows (their copies are still on the destination). Default: it stays
   blocked; removing a stack's copies is a later, explicit action.
2. Creating a repository and choosing a stack's destination need the admin role but no
   step-up code. Default: admin only, no step-up (neither carries credentials nor deletes).
3. A repository marked `missing` (point 20) is never made again automatically. Default: the
   admin fixes the mount or server; an explicit "create anew" action comes with a later stage.

The earlier owner questions are answered under "Resolved decisions (10 Dec)".

Technical:

1. NFS was not tested: a `local` destination is a path; mounting is the host's job.
2. MinIO tested only through a community fork (upstream images withdrawn); no cloud S3 tested.
3. FTPS tested only against vsftpd; QNAP and other NAS FTP servers may behave differently.
4. `--ca-cert` replacing or extending system roots: not checked.
5. Object lock and versioning on S3 with restic lock files and Ferryway's prune: not tested
   (security guide already says so).
6. Closed: no test-only endpoint (see resolved point 5).
