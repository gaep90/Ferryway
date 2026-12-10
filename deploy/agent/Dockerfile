# Ferryway agent image. Build from the repository root:
#
#   docker build -f deploy/agent/Dockerfile --build-arg VERSION=0.0.0-dev -t ferryway-agent:dev .
#
# Final image: scratch with the static binary, CA certificates and an empty /state.
# restic and the Compose plugin are added in later stages.
#
# The agent runs as root on purpose: it needs the Docker socket, which is
# owned by root:docker on the host with mode 0660, and the docker group id
# differs between hosts. Access to the socket is equivalent to root on the node
# anyway (https://docs.docker.com/engine/security/#docker-daemon-attack-surface);
# the security boundary is the closed list of operations, not the user id.
# Run it with --read-only, --security-opt no-new-privileges, --cap-drop ALL, no published ports
# and no host network (the enrolment command does).

ARG GO_VERSION=1.27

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
# The agent trusts only the pinned Ferryway CA; system CA certificates are kept
# for later stages (registries, destinations reached by the service container).
COPY --from=build /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/ca-certificates.crt
COPY --from=build /out/ferryway-agent /usr/local/bin/ferryway-agent
# Empty state dir for the state volume. A named volume mounted here was seen as
# 0755 (Engine 29.10); the agent sets 0700 at start.
COPY --from=build /out/state /state
USER 0:0
ENV FERRYWAY_STATE_DIR=/state
VOLUME ["/state"]
ENTRYPOINT ["/usr/local/bin/ferryway-agent"]
