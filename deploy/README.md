# Deploy

Container images and Compose files. Images are built locally with `./dev images`
(`ferryway-central:dev`, and `ferryway-agent:dev` when `deploy/agent/Dockerfile` exists);
nothing is pushed to a registry yet.

## Central (`deploy/central/`)

| File | Content |
| --- | --- |
| `Dockerfile` | Multi-stage: web build (`node:24-alpine`), Python app with uv (`python:3.13-slim`); runs as uid/gid 10001, tzdata present, web served from `FERRYWAY_WEB_DIR` |
| `compose.yaml` | Services `app` and `caddy` (2.11.9), volumes `data` and `caddy-data` |
| `Caddyfile` | Internal proxy of the agent port: mutual TLS, identity headers for the app |

Ports:

| Port | Service | Published | Use |
| --- | --- | --- | --- |
| 8080 | app | yes, behind your HTTPS reverse proxy | web interface and `/api/v1` |
| 8443 | caddy | yes, directly (no TLS-terminating proxy in front) | agents: enrolment, channel |
| 8081 | app | never; network `agent-endpoint` (internal, app and caddy only) | agent endpoints behind Caddy |

The host side of the 8443 mapping must equal the agent port entered in the setup wizard: the
enrolment command points agents at that port. Set `FERRYWAY_AGENT_PORT` (default 8443) when
you start Compose, for example `FERRYWAY_AGENT_PORT=9443 docker compose ... up -d`.

The app trusts the client identity headers on 8081 only from Caddy: Caddy adds a shared
secret to every forwarded request (`X-Ferryway-Proxy-Auth`, read from
`/data/pki/agent-endpoint/proxy.secret`, mode 0600, created by the app) and the app refuses
requests without it. Never publish 8081 and do not attach other containers to the
`agent-endpoint` network.

The app writes the agent port certificate, its key (mode 0600), the CA certificate and the
proxy secret into `/data/pki/agent-endpoint/`; Caddy mounts only that directory (volume `subpath`, Docker Engine
26 or later) and runs with the same uid/gid as the app. The app reloads Caddy through the
admin socket `caddy-admin.sock` in the same directory when the certificate changes (setup
finished, agent host changed, 30 days before expiry); a failed reload is retried every minute. Before the setup wizard is completed
the files hold throw-away material so that Caddy can start.

Quick start (example values only):

```sh
./dev images
docker compose -f deploy/central/compose.yaml up -d
docker compose -f deploy/central/compose.yaml logs app | grep 'Setup code'
```

## Licences in the images

Both images carry Ferryway's `LICENSE` and `THIRD-PARTY-NOTICES.md` (repository root) in
`/usr/share/doc/ferryway/`, and the licence texts of the third-party code they hold in
`/usr/share/doc/ferryway/third-party/`:

| Image | Folder | Content |
| --- | --- | --- |
| central | `restic-0.20.0/`, `rclone-1.76.1/` | from `deploy/licenses/`; `MODULES` lists the Go libraries inside the program |
| central | `psycopg-binary-3.3.10/`, `cryptography-51.0.1/`, `argon2-cffi-bindings-26.2.0/` | `LIBRARIES`: the native libraries inside the wheel |
| both | `texts/` | licence texts named by the `MODULES` and `LIBRARIES` files, each stored once |
| central | `web/<package>@<version>/` | licence files of the npm packages of the interface (`tools/notices/web-licences.mjs`); a package that publishes none takes it from `deploy/licenses/npm/` |
| agent | `restic-0.20.0/`, `compose-5.8.0/` | from `deploy/licenses/`, `MODULES` included |
| agent | `go/<module>@<version>/`, `go/std/` | licence files of the Go modules linked into the agent and of the Go standard library |

The Python packages of the central keep their licence files in the virtual environment
(`/opt/ferryway/venv/lib/python3.13/site-packages/*.dist-info/`).

`deploy/licenses/<tool>-<version>/` holds the texts of the programs copied from their official
images, fetched from the upstream repository at the release tag; `SOURCE` gives the licence,
the address and the SHA-256 of each file. Bumping restic, rclone, Compose or Caddy means
fetching the new texts into a new folder, removing the old one, updating the `COPY
deploy/licenses/...` lines of the Dockerfiles, then running `./dev notices-collect` (not needed
for Caddy; network, about 3 GB of temporary files) and `./dev notices`; a test fails until the
folders, the pins and `THIRD-PARTY-NOTICES.md` agree. `./dev notices` also has to run after
any change to `central/uv.lock`, the `go.mod` files or `web/package-lock.json`.
`deploy/licenses/npm/<package>@<version>/` holds, with the same `SOURCE`, the upstream text of an
npm package that publishes no licence file: the image build stops when one is missing.

`./dev notices-collect` reads the module list from the pinned programs themselves (`go version
-m`, amd64 and arm64), takes the licence files of each module from the Go module proxy at the
checksum recorded in the program, and rewrites `MODULES` and `texts/`. It stops at a licence it
does not know. `LIBRARIES` is kept by hand: when the lock file moves
`psycopg-binary`, `cryptography` or `argon2-cffi-bindings`, a test fails until a new folder lists what the new wheels hold (file names in
`psycopg_binary.libs/`, versions from the SBOM in the wheel's `.dist-info/sboms/` and from the
build scripts of that release, as each `evidence` line says); `./dev notices-collect` then
fetches the new texts.
