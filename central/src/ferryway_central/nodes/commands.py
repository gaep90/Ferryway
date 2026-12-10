"""Shell commands shown to the administrator: start an agent (enrolment) and remove it.

The agent container (see ``deploy/agent``) reads ``FERRYWAY_CENTRAL_URL``,
``FERRYWAY_ENROLL_TOKEN`` and ``FERRYWAY_CA_FINGERPRINT``, keeps its key and certificate in
the ``/state`` volume and needs the Docker socket. It has no listening port and runs without
Linux capabilities.
"""

import ipaddress
import shlex

CONTAINER_NAME = "ferryway-agent"
STATE_VOLUME = "ferryway-agent-state"
DOCKER_SOCKET = "/var/run/docker.sock"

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


def run_command(*, image: str, central_url: str, token: str, ca_fingerprint: str) -> str:
    """``docker run`` line that starts and enrols an agent. Contains the token: show it only in
    the one-time enrolment response."""
    parts = [
        "docker",
        "run",
        "-d",
        "--name",
        CONTAINER_NAME,
        "--restart",
        "unless-stopped",
        "--read-only",
        "--security-opt",
        "no-new-privileges",
        # The agent runs as root only to open the Docker socket, which root owns: it needs no
        # Linux capability (no CAP_DAC_OVERRIDE, CAP_NET_RAW, ...); checked by ./dev e2e.
        "--cap-drop",
        "ALL",
        "-v",
        f"{DOCKER_SOCKET}:{DOCKER_SOCKET}",
        "-v",
        f"{STATE_VOLUME}:/state",
        "-e",
        f"{ENV_CENTRAL_URL}={central_url}",
        "-e",
        f"{ENV_ENROLL_TOKEN}={token}",
        "-e",
        f"{ENV_CA_FINGERPRINT}={ca_fingerprint}",
        image,
    ]
    return shlex.join(parts)


def removal_command() -> str:
    """Commands that remove the agent container and its state volume from a node."""
    return f"docker rm -f {CONTAINER_NAME} && docker volume rm {STATE_VOLUME}"
