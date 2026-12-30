# Ferryway central image: web interface + API (8080) and agent endpoints (8081).
# Build from the repository root (./dev images does this):
#   docker build -f deploy/central/Dockerfile -t ferryway-central:dev .
# Base images match the ./dev toolchain images.
ARG PYTHON_IMAGE=python:3.13-slim
ARG NODE_IMAGE=node:24-alpine
# Same Debian release as PYTHON_IMAGE: the NFS helper uses its C library.
ARG GO_IMAGE=golang:1.27-trixie

# --- web interface ------------------------------------------------------------------------
FROM ${NODE_IMAGE} AS web
WORKDIR /src/web
COPY web/package.json web/package-lock.json ./
RUN npm ci --no-audit --no-fund
# Licence files of the npm packages in the built interface (THIRD-PARTY-NOTICES.md).
COPY tools/notices/web-licences.mjs /src/tools/notices/
COPY deploy/licenses/npm /src/deploy/licenses/npm
RUN node /src/tools/notices/web-licences.mjs package-lock.json /out/licenses/web /src/deploy/licenses/npm
COPY web/ ./
RUN npm run build

# --- Python application in a virtual environment ---------------------------------------------
FROM ${PYTHON_IMAGE} AS build
ARG UV_VERSION=0.13.13
RUN pip install --no-cache-dir --disable-pip-version-check uv==${UV_VERSION}
ENV UV_PROJECT_ENVIRONMENT=/opt/ferryway/venv \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_NO_CACHE=1
WORKDIR /src/central
COPY central/pyproject.toml central/uv.lock ./
# Dependencies first (cached layer), exact versions from uv.lock; no dev extra.
RUN uv sync --frozen --no-install-project
COPY central/src ./src
RUN uv sync --frozen --no-editable

# --- NFS helper (tools/nfs) --------------------------------------------------------------------
FROM ${GO_IMAGE} AS nfs
# Only the static library is left, so nothing has to be installed in the final image.
RUN apt-get update -qq \
 && apt-get install -y -qq --no-install-recommends libnfs-dev >/dev/null \
 && rm /usr/lib/*/libnfs.so
WORKDIR /src/tools/nfs
COPY tools/nfs/go.mod tools/nfs/go.sum ./
RUN go mod download
COPY tools/nfs/ ./
RUN go vet . && go build -trimpath -ldflags "-s -w" -o /out/ferryway-nfs . \
 && install -D -m 0644 /usr/share/doc/libnfs-dev/copyright /out/licenses/libnfs/copyright \
 && cp /usr/share/common-licenses/LGPL-2.1 /out/licenses/libnfs/ \
 && dpkg-query -W -f '${source:Package} ${Version}\n' libnfs-dev > /out/licenses/libnfs/VERSION \
 && install -D -m 0644 "$(go env GOROOT)/LICENSE" /out/licenses/go/std/LICENSE \
 && go list -deps -f '{{with .Module}}{{if not .Main}}{{.Path}}@{{.Version}} {{.Dir}}{{end}}{{end}}' . \
      | sort -u | while read -r mod dir; do \
        install -D -m 0644 "$dir/LICENSE" "/out/licenses/go/$mod/LICENSE" || exit 1; \
      done

# --- runtime -------------------------------------------------------------------------------
FROM ${PYTHON_IMAGE}
# Time zone data for the IANA zones used by schedules (Debian package tzdata, part of the
# base image); fail the build if it is ever missing.
RUN test -f /usr/share/zoneinfo/Europe/Rome \
 && groupadd --system --gid 10001 ferryway \
 && useradd --system --uid 10001 --gid 10001 --home-dir /data --no-create-home \
      --shell /usr/sbin/nologin ferryway \
 && install -d -o 10001 -g 10001 -m 0700 /data \
 && install -d -o 10001 -g 10001 -m 0755 /run/ferryway/rclone \
 && install -d -o 10001 -g 10001 -m 0700 /cache/restic \
 && install -d -o 10001 -g 10001 -m 0700 /srv/ferryway-backup
# restic and rclone (versions fixed for phase 1, owner decision of 10 Dec), copied from their
# official images at the paths used by the stage 5 checks. rclone serves each destination
# (append-only) and is spawned by restic for the central's own maintenance.
COPY --from=restic/restic:0.20.0 /usr/bin/restic /usr/bin/restic
COPY --from=rclone/rclone:1.76.1 /usr/local/bin/rclone /usr/local/bin/rclone
# NFS destinations: rclone starts it in place of ssh.
COPY --from=nfs /out/ferryway-nfs /usr/bin/ferryway-nfs
COPY --from=nfs /out/licenses /usr/share/doc/ferryway/third-party
COPY --from=build /opt/ferryway/venv /opt/ferryway/venv
COPY --from=web /src/web/dist /opt/ferryway/web
# Licences (stage 12 design item 18): Ferryway's, the notices file, the texts of the programs
# copied above (deploy/licenses/, same versions as the COPY --from lines) and of the npm
# packages of the interface. The Python packages keep theirs in the venv's .dist-info folders.
COPY LICENSE THIRD-PARTY-NOTICES.md /usr/share/doc/ferryway/
COPY deploy/licenses/restic-0.20.0 /usr/share/doc/ferryway/third-party/restic-0.20.0
COPY deploy/licenses/rclone-1.76.1 /usr/share/doc/ferryway/third-party/rclone-1.76.1
# Libraries inside restic, rclone and three Python wheels: lists above and below, texts here.
COPY deploy/licenses/psycopg-binary-3.3.10 /usr/share/doc/ferryway/third-party/psycopg-binary-3.3.10
COPY deploy/licenses/argon2-cffi-bindings-26.2.0 /usr/share/doc/ferryway/third-party/argon2-cffi-bindings-26.2.0
COPY deploy/licenses/cryptography-51.0.1 /usr/share/doc/ferryway/third-party/cryptography-51.0.1
COPY deploy/licenses/texts /usr/share/doc/ferryway/third-party/texts
COPY --from=web /out/licenses/web /usr/share/doc/ferryway/third-party/web
# Published images only (docs/dev/publishing-images.md): empty means 0.0.0 and ferryway-agent:dev.
ARG VERSION=
ARG AGENT_IMAGE=
ENV PATH=/opt/ferryway/venv/bin:$PATH \
    FERRYWAY_VERSION=$VERSION \
    FERRYWAY_AGENT_IMAGE=$AGENT_IMAGE \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    FERRYWAY_DATA_DIR=/data \
    FERRYWAY_WEB_DIR=/opt/ferryway/web
# Inventories of the nodes exclude every container with this label (image labels are part of a
# container's Config.Labels), so a central that runs on a node is never backed up as a stack.
LABEL io.ferryway.component=central \
      org.opencontainers.image.source=https://github.com/gaep90/Ferryway
# Same user and group id as the internal proxy (caddy) in compose.yaml: it reads the agent
# port key written here with mode 0600.
USER 10001:10001
# /run/ferryway/rclone: unix sockets of the rclone processes, shared with the internal proxy.
# /cache/restic: restic's cache for maintenance. Both are volumes in compose.yaml; the
# directories exist here so that a new named volume starts with the right owner.
# /srv/ferryway-backup: the same for a volume used as a local destination (docs/install.md).
VOLUME /data
# Only the web interface: 8081 (agent endpoints) must never be published (it is meant for the
# internal proxy alone, see compose.yaml), so it is not declared here and "docker run -P"
# cannot publish it.
EXPOSE 8080
HEALTHCHECK --interval=10s --timeout=3s --start-period=60s --retries=3 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=2)"]
CMD ["ferryway-central"]
