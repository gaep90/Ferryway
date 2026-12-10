# Ferryway agent image. Build from the repository root:
#
#   docker build -f deploy/agent/Dockerfile --build-arg VERSION=0.0.0-dev -t ferryway-agent:dev .
#
# Final image: scratch with the static binary, CA certificates, the standalone
# Compose binary, restic and an empty /state.
#
# Compose: pinned 5.8.0 (spikes/stage4 K2: 5.0.1 computes wrong config hashes
# for services with env_file; 5.7.1 and 5.8.0 are correct). docker/compose-bin
# is a scratch image holding only /docker-compose, byte-identical to the release
# binary, for linux/amd64 and linux/arm64 (K13). It runs standalone, without the
# Docker CLI, HOME, a config dir or DOCKER_HOST (K13; standalone use:
# https://docs.docker.com/compose/install/standalone/). The agent calls it only
# inside the definition helper service container.
#
# The agent runs as root on purpose: it needs the Docker socket, which is
# owned by root:docker on the host with mode 0660, and the docker group id
# differs between hosts. Access to the socket is equivalent to root on the node
# anyway (https://docs.docker.com/engine/security/#docker-daemon-attack-surface);
# the security boundary is the closed list of operations, not the user id.
# Run it with --read-only, --security-opt no-new-privileges, --cap-drop ALL, no published ports
# and no host network (the enrolment command does).

ARG GO_VERSION=1.27
ARG COMPOSE_VERSION=v5.8.0
# restic: pinned 0.20.0 (stage 6 B3). The official image holds the release
# binary at /usr/bin/restic; the agent runs it only inside the backup service
# container ("backup-helper" execs it). Stage 6 track: this stage was not built
# here (image builds were not allowed); the integration test ran the same
# binary from restic/restic:0.20.0 with the agent binary mounted as the helper.
ARG RESTIC_VERSION=0.20.0

# Target platform on purpose (no --platform=$BUILDPLATFORM): the binary must match the image.
FROM docker/compose-bin:${COMPOSE_VERSION} AS compose

FROM restic/restic:${RESTIC_VERSION} AS restic

FROM --platform=$BUILDPLATFORM golang:${GO_VERSION}-alpine AS build
ARG TARGETOS
ARG TARGETARCH
ARG VERSION=0.0.0-dev
WORKDIR /src/agent
COPY agent/go.mod agent/go.sum ./
RUN go mod download
COPY agent/ ./
RUN CGO_ENABLED=0 GOOS=${TARGETOS:-linux} GOARCH=${TARGETARCH} \
    go build -trimpath -ldflags "-s -w -X ferryway/agent/internal/version.Version=${VERSION}" \
      -o /out/ferryway-agent ./cmd/ferryway-agent \
 && mkdir -p /out/state && chmod 0700 /out/state

FROM scratch
# Every container carrying this label is left out of the inventory.
LABEL io.ferryway.component=agent
# The agent trusts only the pinned Ferryway CA; system CA certificates are kept
# for later stages (registries, destinations reached by the service container).
COPY --from=build /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/ca-certificates.crt
COPY --from=build /out/ferryway-agent /usr/local/bin/ferryway-agent
COPY --from=compose /docker-compose /usr/local/bin/docker-compose
COPY --from=restic /usr/bin/restic /usr/local/bin/restic
# Empty state dir for the state volume. A named volume mounted here was seen as
# 0755 (Engine 29.10); the agent sets 0700 at start.
COPY --from=build /out/state /state
USER 0:0
ENV FERRYWAY_STATE_DIR=/state
VOLUME ["/state"]
ENTRYPOINT ["/usr/local/bin/ferryway-agent"]
