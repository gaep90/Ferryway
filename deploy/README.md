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
