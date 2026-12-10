# Stage 5 – external behaviour checks (destinations and data path)

Date: 2026-12-10. Host: Docker Engine 29.10.0, x86_64, LXC.
Rerun: `./run-all.sh` (needs Docker, the pinned images and network access for two Alpine
packages). Logs, with host paths masked, go to `out/`. About 1 GB of random test data on named
volumes, removed at the end. All names and values are invented test data; passwords are
throwaway test values. Every Docker object is named `fwprep5-s5-*` and only those are removed
(another check job on the same host uses `fwprep5-s6-*`). No image is built.
Each claim is marked **tested** (with its script) or **docs** (with a link).

## Versions tested

| Tool | Version | How |
| --- | --- | --- |
| restic | 0.20.0 | `restic/restic:0.20.0` |
| rclone | 1.76.1 | `rclone/rclone:1.76.1`; its binary is copied from that image into restic's container for the `rclone:` backend |
| Caddy | 2.11.9 | `caddy:2.11.9` |
| Samba (SMB server) | 4.21.9 | `alpine:3.22` + package `samba=4.21.9-r1` installed at start |
| OpenSSH (SFTP server) | 10.3p1 | `linuxserver/openssh-server:10.3_p1-r2-ls246` |
| vsftpd (FTP, FTPS explicit and implicit) | 3.0.5 | `alpine:3.22` + package `vsftpd=3.0.5-r2` installed at start |
| Garage (S3) | 2.6.0 | `dxflrs/garage:v2.6.0` |
| MinIO (S3) | community fork "Silo", release 2026-08-04 | `pgsty/minio:RELEASE.2026-08-04T00-00-00Z@sha256:b6bfe7239bfc83fb90d31612d9704d86039dd714f7904b3f1ad68f211e602372` |
| Permission endpoint stub | Python 3.13 | `python:3.13-alpine`, `proxy/authz_stub.py` |
| Clients | curl 8.17.0; OpenSSL 3.5.4 for the test PKI | `curlimages/curl:8.17.0`, `alpine/openssl:3.5.4` |

MinIO note: the upstream project no longer publishes images. On 2026-12-10 `minio/minio`
answered "object not found" on Docker Hub, and `quay.io/minio/minio` had no manifest. The fork
keeps MinIO's S3 API, entrypoint and variables. A result on it is not a result on an official
MinIO build.

## Results

| # | Check | Script | Result |
| --- | --- | --- | --- |
| D1 | rclone backends configured from environment variables only; add-destination probe; free space; `serve restic --append-only` on each backend | `d1-backends.sh` | PASS on local, SMB, SFTP, FTP, FTPS explicit, FTPS implicit, Garage and the MinIO fork. Passwords must be obscured. `about` works only on local, SMB and SFTP |
| D1b | FTPS against vsftpd: TLS 1.3 and the cipher list | `d1b-ftps-tls13.sh` | PASS. TLS 1.3 loses uploads at random. TLS 1.2 with `ssl_ciphers=HIGH` works |
| D2 | One rclone per destination on a unix socket; Caddy route with forward_auth on every request; mutual TLS | `d2-data-route.sh` | PASS: P8, P9, revocation during a backup, path tricks, a new destination without reload. An rclone restart fails the backup in flight, 3 of 3 |
| D3 | Repository lifecycle run by the central (`restic -r rclone:`) | `d3-repository.sh` | PASS on all kinds. Exit codes 10 and 12; a second init is refused; chunker parameters are copied |
| D4 | Maintenance without append-only; locks against a node session; object cache | `d4-maintenance.sh` | PASS. prune, forget and check refuse to run while a node backs up |

## D1 – backends (tested, `d1-backends.sh`)

Every remote is named `DEST` and defined only by `RCLONE_CONFIG_DEST_<OPTION>` variables, with
`--config ""`. The option names are those of `rclone help backend <type>`. Docs:
<https://rclone.org/docs/> ("take `RCLONE_CONFIG_` + name of remote + `_` + name of config file
option and make it all uppercase").

The steps per backend:
1. Probe: write `ferryway-probe-<n>` with `rcat`, read it back, `deletefile`, check it is gone.
2. `about --json`.
3. `serve restic --append-only` on `<root>/repos`.
4. Through that server: restic init and a 20 MB backup.
5. Try to delete: a raw `DELETE` of a snapshot (expect 403) and `restic forget` (expect refused).
6. `restic check`.

| Kind | Settings | Probe | `about` | Append-only serve |
| --- | --- | --- | --- | --- |
| local | `TYPE=local` | PASS, 5.0 s | total/used/free | PASS |
| smb | `HOST USER PASS`; path `<share>/<root>` | PASS, 5.9 s | total/used/free | PASS |
| sftp | `HOST PORT USER PASS HOST_KEYS SHELL_TYPE=none` | PASS, 4.0 s | total/used/free | PASS |
| ftp | `HOST USER PASS` | PASS, 3.8 s | "doesn't support about" | PASS |
| ftps explicit | adds `EXPLICIT_TLS=true`, `RCLONE_CA_CERT`, `DISABLE_TLS13=true` | PASS, 3.7 s | not supported | PASS |
| ftps implicit | adds `TLS=true PORT=990`, and the same CA and TLS settings | PASS, 4.7 s | not supported | PASS |
| Garage | `TYPE=s3 PROVIDER=Other ENDPOINT REGION=garage ACCESS_KEY_ID SECRET_ACCESS_KEY FORCE_PATH_STYLE=true` | PASS, 3.8 s | "S3 bucket … doesn't support about" | PASS |
| MinIO fork | `PROVIDER=Minio …` | PASS, 3.7 s | not supported | PASS |

Findings:

- With `--config ""`, rclone reads and writes no config file and prints no "config file not
  found" notice. For rclone started by restic, `RCLONE_CONFIG=notfound` has the same effect
  (tested). Docs: if the location is set to an empty string or to a file named `notfound`,
  rclone keeps the configuration in memory only.
- Passwords must be obscured. A clear `smb` password fails with "input too short when revealing
  password - is it obscured?". The help for `sftp` and `ftp` says "Input to this must be
  obscured". A password with `,` `:` `"` `$` and a space works when obscured and passed through
  the environment.
- A connection string (`:smb,host=…,pass=<obscured>:backup`) puts the password in the process
  command line (`/proc/1/cmdline`), which any local user can read. A remote defined in the
  environment keeps it out of the command line. It is then in `/proc/<pid>/environ`, which has
  mode 0400 and belongs to the process owner.
- `rclone reveal` turns an obscured value back into the password, so obscuring protects nothing.
- SFTP host keys:
  - With no `host_keys`, any host key is accepted (notice: "No host key validation is being
    performed").
  - A wrong `HOST_KEYS` is refused ("host key mismatch"); the right one works.
  - `--sftp-pin-host-key` writes `host_keys` into a config file, and only after a successful
    login. With a wrong password nothing is written, and with an in-memory config the key is
    lost.
  - `SHELL_TYPE=none` works for the probe, restic and `about`.
- FTP:
  - vsftpd hides files whose names start with a dot. rclone's upload check then fails ("update
    getinfo: object not found"), so probe names must not start with a dot.
  - The ftp backend checks the server certificate and its host name. It honours
    `RCLONE_CA_CERT` for a private CA; without it the error is "certificate signed by unknown
    authority".
- vsftpd 3.0.5 run as PID 1 in a container exits with code 139 shortly after the first login
  session ends. `docker run --init` avoids it. This affects the test server only, not Ferryway.
- `about` works only on local, SMB and SFTP. FTP and both S3 servers answer "doesn't support
  about".
- NFS was **not** tested. For rclone, an NFS share mounted on the host is a local path.

## D1b – FTPS and TLS 1.3 (tested, `d1b-ftps-tls13.sh`)

Each case: 10 uploads of 4 MB, explicit FTPS, rclone 1.76.1, vsftpd 3.0.5.

| vsftpd ciphers | rclone TLS | Result |
| --- | --- | --- |
| default | TLS 1.3 (rclone's default) | 1 ok, 9 failed: "426 Failure reading network stream". An earlier run gave 4 ok, 6 failed. A 100 kB file always passed |
| default | TLS 1.2 only (`disable_tls13=true`) | 0 ok: "tls: handshake failure". vsftpd's default cipher list has no cipher rclone accepts |
| `ssl_ciphers=HIGH` | TLS 1.2 only (`disable_tls13=true`) | 10 ok |

A small probe file passes even when backups would fail, so the add test must upload several
larger files over FTPS. Only vsftpd was tested.

## D2 – data route (tested, `d2-data-route.sh`, `proxy/Caddyfile`, `proxy/authz_stub.py`)

Setup:
- rclone: one `rclone serve restic --append-only` per destination, as uid 10001. It listens on
  `unix:///run/ferryway/rclone/<destination-uuid>.sock`, on a volume shared with Caddy (also
  uid 10001). It also listens on TCP :8080, used only for the throughput baseline.
- Caddy: as in `deploy/central/Caddyfile` from stage 3 (`verify_if_given`, `@certified`,
  `request_header -X-Ferryway-*`, proxy secret), plus a route for
  `/repo/<destination>/<repository>/`. The route runs forward_auth, then `uri strip_prefix`,
  then `reverse_proxy unix//…/{re.repo.1}.sock` with `flush_interval -1`.
- Stub: allows a request only when it carries the proxy secret, a grant exists for (fingerprint,
  destination, repository, mode), and the raw URI is a well-formed restic REST path. Allowed
  methods depend on the grant mode.
- Repositories are created by the central, as in D3.

| Case | Result |
| --- | --- |
| Socket file | `srwxr-xr-x`, owner uid 10001. uid 10002 cannot connect; uid 10001 can. `HEAD /<random>/config` over the socket answers 404 |
| No client certificate | 403 |
| Certificate from another CA | TLS handshake refused |
| node-a, no grant, own repository | refused |
| node-a with a write grant, backup | works |
| P9: node-a on node-b's repository (same destination), and node-b on node-a's | refused, both |
| Client sends its own `X-Ferryway-Client-Fingerprint`, `-Original-Uri`, `-Proxy-Auth` | headers dropped, 403 |
| P8: `DELETE` of a snapshot | 403 (permission endpoint) |
| P8: `restic forget` | refused |
| P8: `POST` over an existing key file | 403 from append-only rclone; the stub had allowed it |
| `POST /?create=true` | 403 |
| Read grant: `restic restore` with a lock / `restic --no-lock restore` / backup | refused / works / refused |
| Paths `..`, `%2e%2e`, `%2E%2E%2F`, `//`, `?x=1`, `/repo/A/../B/…`, `data/../../` (curl `--path-as-is`) | 403 each. Every one reached the endpoint, which judged the raw URI |
| New destination: rclone started after Caddy, repository created | backup works without reloading Caddy (the upstream is a placeholder) |
| That destination's rclone stopped with SIGTERM | 502. Started again: 200 (SIGTERM removes the socket file) |
| Grant removed during a 200 MB backup (upload limited to 4 MiB/s), P3 data part | restic stops with exit 1 about 10 s later: "unable to save snapshot … 403". Its lock stays, because deleting the lock is refused too. Central `unlock --remove-all` and `check`: ok |
| Throughput, 200 MB of random data | direct TCP 2.3 s, through Caddy 3.3 s, 25 permission calls. Earlier runs: 2.5/3.8, 3.9/5.6 and 10.7/9.1 s |
| rclone killed with SIGKILL | the socket file stays, and the new rclone exits with "bind: address already in use" until the file is removed |
| Restart test: SIGKILL 5, 7 and 9 s into a 120 MB upload (limited to 4 MiB/s), about 8 s down, 3 trials | Each trial: restic retried 19–20 requests that got 502, then exited 1 with "unable to save snapshot … 403". rclone logged "file already exists, refusing to overwrite in append-only mode". 0 of 3 backups survived. No `*.partial` files. `check --read-data`: no damage, "16 additional files … likely contain duplicate data" |

Caddy findings (Caddy 2.11.9):

- In a Caddyfile argument, braces are placeholders. A `path_regexp` with `{8}` quantifiers never
  matched (tested); the matcher uses `[0-9a-f-]+` instead.
- In a Caddyfile, `handle` sorts before `route`. A `route @repo` next to a catch-all
  `handle { respond 404 }` is never reached (tested); the data route is written as
  `handle @repo { route {…} }`.
- A placeholder upstream on a unix socket works without a port (tested). The docs say "When
  using placeholders, a port must be included"
  (<https://caddyserver.com/docs/caddyfile/directives/reverse_proxy>).
- `flush_interval -1` disables response buffering (same page, "low-latency mode").
- Path matchers see the cleaned path: `/repo/A/../B/…` matched the route. forward_auth receives
  the raw URI through `{http.request.orig_uri}` (tested).

## D3 – repositories created by the central (tested, `d3-repository.sh`)

The central runs `restic -o rclone.program=/opt/rclone/rclone -r rclone:DEST:<root>/repos/<uuid>`.
restic then starts `rclone serve restic --stdio --b2-hard-delete` (the default `rclone.args`,
from `restic options`). That rclone process reads the `RCLONE_CONFIG_DEST_*` variables it
inherits.

| Case | Result |
| --- | --- |
| init and `cat config` on local, SMB, SFTP, FTPS explicit, Garage, MinIO fork | PASS on each; repository version 2 |
| Second init on the same path | exit 1, "config file already exists"; keys unchanged |
| Missing repository (`snapshots`) | exit 10 |
| Wrong password | exit 12 |
| Password with `,` `:` `"` `$` and a space | init and open work |
| `init --from-repo P --copy-chunker-params`, different password given through `RESTIC_FROM_PASSWORD` | same chunker polynomial as P. A plain init gets a different one |
| `restic copy` from P to S (copied parameters) and to S2 (own parameters), then a direct backup of the same 60 MB into each | S: `data_added` 0 bytes. S2: 62,919,592 bytes |
| Catalog at `<root>/catalog`, node serve root `<root>/repos`. Requests sent straight to rclone: `/../catalog/config`, `/%2e%2e/…`, `/<repo>/../../…`, `/..%2fcatalog/…` | 400 each. Control request `/<repo>/config`: 200 |

Docs: exit codes at <https://restic.readthedocs.io/en/stable/075_scripting.html> (10 and 11
since 0.17.0, 12 since 0.17.1). The chunker requirement for `restic copy` is at
<https://restic.readthedocs.io/en/stable/045_working_with_repos.html>.

## D4 – maintenance and locks (tested, `d4-maintenance.sh`)

Setup: three node backups through the append-only route. The central works through `rclone:`.

| Case | Result |
| --- | --- |
| `forget <id>` | removes exactly that snapshot |
| `prune` | repacks and deletes (28 MiB repacked) |
| `check --read-data-subset=1/8` and `=5%` | ok |
| Node backup after that prune, through the long-lived serve process (default `--cache-objects`) | works; `check` ok |
| While a node backup holds its lock (upload limited to 4 MiB/s): `prune` / `forget <id>` / `check` / `snapshots` | exit 11 "repository is already locked" / 11 / 11 / 0 |
| `prune --retry-lock 5m` during the node backup | waited, then ran (77 s); the node backup exited 0 |
| Central `check --read-data` killed with SIGKILL | its exclusive lock stays |
| Node backup against that lock | exit 11, "already locked exclusively" |
| Node `unlock --remove-all` without a grant / with a write grant | refused / allowed (append-only allows deleting locks) |
| Central `unlock --remove-all`, then `check` | ok |

In restic 0.20.0, `check` takes an exclusive lock: it conflicted with the node's shared lock.
The object cache was tested on the local backend only.

## Open questions

1. NFS mounts were not tested; for rclone they are a local path.
2. MinIO was tested only through the fork. No cloud S3 provider was tested. `about` is not
   supported on S3, so free space there is unknown.
3. FTPS was tested only against vsftpd. Other NAS FTP servers may behave differently with
   TLS 1.3.
4. Not checked: whether `--ca-cert` replaces or extends the system CA roots.
5. An rclone restart during a backup failed it in every trial, because append-only refuses the
   retried file. Making restic accept "already exists" as success would be a change in restic.
   It was not explored further.
6. Not tested: S3 object lock and versioning together with restic lock files.
