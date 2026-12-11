"""How an agent container is started: the ``docker run`` line shown to the administrator
(enrolment) and the Docker create body sent through Portainer (stage 4). One description,
:func:`agent_spec`, feeds both, so they always carry the same values.

The agent container (see ``deploy/agent``) reads ``FERRYWAY_CENTRAL_URL``,
``FERRYWAY_ENROLL_TOKEN`` and ``FERRYWAY_CA_FINGERPRINT``, keeps its key and certificate in
the ``/state`` volume and needs the Docker socket. It has no listening port and runs without
Linux capabilities. The label ``io.ferryway.component=agent`` excludes it from inventories.
"""

import ipaddress
import shlex
from dataclasses import dataclass, field
from typing import Any

CONTAINER_NAME = "ferryway-agent"
STATE_VOLUME = "ferryway-agent-state"
DOCKER_SOCKET = "/var/run/docker.sock"
COMPONENT_LABEL = "io.ferryway.component"
"""Label on every Ferryway container (agent, central, service containers): inventories
exclude them."""

ENV_CENTRAL_URL = "FERRYWAY_CENTRAL_URL"
ENV_ENROLL_TOKEN = "FERRYWAY_ENROLL_TOKEN"  # noqa: S105 - variable name, not a value
ENV_CA_FINGERPRINT = "FERRYWAY_CA_FINGERPRINT"


def agent_url(host: str, port: int) -> str:
    """URL of the agent port as agents reach it (IPv6 addresses in brackets)."""
    try:
        if isinstance(ipaddress.ip_address(host), ipaddress.IPv6Address):
            host = f"[{host}]"
    except ValueError:
        pass
    return f"https://{host}:{port}"


@dataclass(frozen=True, repr=False)
class AgentSpec:
    """Everything that defines the agent container. ``env`` holds the enrolment token."""

    image: str
    env: dict[str, str] = field(default_factory=dict)
    name: str = CONTAINER_NAME
    labels: dict[str, str] = field(default_factory=lambda: {COMPONENT_LABEL: "agent"})
    binds: tuple[str, ...] = (f"{DOCKER_SOCKET}:{DOCKER_SOCKET}", f"{STATE_VOLUME}:/state")
    restart: str = "unless-stopped"
    read_only: bool = True
    cap_drop: tuple[str, ...] = ("ALL",)
    security_opt: tuple[str, ...] = ("no-new-privileges",)

    def __repr__(self) -> str:
        return f"AgentSpec(image={self.image!r})"


def agent_spec(*, image: str, central_url: str, token: str, ca_fingerprint: str) -> AgentSpec:
    return AgentSpec(
        image=image,
        env={
            ENV_CENTRAL_URL: central_url,
            ENV_ENROLL_TOKEN: token,
            ENV_CA_FINGERPRINT: ca_fingerprint,
        },
    )


def run_args(spec: AgentSpec) -> list[str]:
    """``docker run`` arguments of ``spec``."""
    parts = ["docker", "run", "-d", "--name", spec.name, "--restart", spec.restart]
    if spec.read_only:
        parts.append("--read-only")
    for opt in spec.security_opt:
        parts += ["--security-opt", opt]
    # The agent runs as root only to open the Docker socket, which root owns: it needs no
    # Linux capability (no CAP_DAC_OVERRIDE, CAP_NET_RAW, ...); checked by ./dev e2e.
    for cap in spec.cap_drop:
        parts += ["--cap-drop", cap]
    for key, value in spec.labels.items():
        parts += ["--label", f"{key}={value}"]
    for bind in spec.binds:
        parts += ["-v", bind]
    for key, value in spec.env.items():
        parts += ["-e", f"{key}={value}"]
    parts.append(spec.image)
    return parts


def create_body(spec: AgentSpec) -> dict[str, Any]:
    """Docker ``POST /containers/create`` body of ``spec`` (sent through Portainer; K9: every
    value comes back unchanged in inspect)."""
    return {
        "Image": spec.image,
        "Env": [f"{key}={value}" for key, value in spec.env.items()],
        "Labels": dict(spec.labels),
        "HostConfig": {
            "Binds": list(spec.binds),
            "RestartPolicy": {"Name": spec.restart},
            "ReadonlyRootfs": spec.read_only,
            "CapDrop": list(spec.cap_drop),
            "SecurityOpt": list(spec.security_opt),
        },
    }


def run_command(*, image: str, central_url: str, token: str, ca_fingerprint: str) -> str:
    """``docker run`` line that starts and enrols an agent. Contains the token: show it only in
    the one-time enrolment response."""
    spec = agent_spec(
        image=image, central_url=central_url, token=token, ca_fingerprint=ca_fingerprint
    )
    return shlex.join(run_args(spec))


def removal_command() -> str:
    """Commands that remove the agent container and its state volume from a node."""
    return f"docker rm -f {CONTAINER_NAME} && docker volume rm {STATE_VOLUME}"
