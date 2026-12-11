"""Agent installation and removal through Portainer's Docker proxy (E3, K9).

Install: pull the agent image (the ``nodes.agent_image`` setting), create the container with
the body built from the same description as the enrolment command
(:func:`ferryway_central.nodes.commands.create_body`), start it (restart fallback for Portainer
Agent 2.39.x). A failed start removes the container again. The enrolment token travels only in
the container's environment, as with the pasted command.
"""

import logging

from ferryway_central.nodes import commands
from ferryway_central.portainer.client import PortainerClient, PortainerError

log = logging.getLogger(__name__)


async def install_agent(client: PortainerClient, endpoint_id: int, spec: commands.AgentSpec) -> str:
    """Pull, create and start the agent container; returns its ID."""
    await client.pull_image(endpoint_id, spec.image)
    try:
        container_id = await client.create_container(
            endpoint_id, spec.name, commands.create_body(spec)
        )
    except PortainerError as err:
        if err.code == "bad_answer":
            # Created, but the answer carried no ID: remove it by name (the caller expires
            # the token it holds).
            try:
                await client.remove_container(endpoint_id, spec.name)
            except PortainerError as rm_err:
                log.warning("the agent container could not be removed: %s", rm_err.code)
        raise
    try:
        await client.start_container(endpoint_id, container_id)
    except PortainerError:
        try:
            await client.remove_container(endpoint_id, container_id)
        except PortainerError as err:
            log.warning("the agent container that did not start could not be removed: %s", err)
        raise
    return container_id


async def remove_agent(client: PortainerClient, endpoint_id: int) -> None:
    """Remove the agent container and its state volume (it holds the revoked certificate and
    key). A container or volume that does not exist any more counts as removed. Both have
    fixed names, so the caller first checks that no other active node runs on that engine or
    environment (a re-enrolled agent there would be removed instead)."""
    for call, target in (
        (client.remove_container, commands.CONTAINER_NAME),
        (client.remove_volume, commands.STATE_VOLUME),
    ):
        try:
            await call(endpoint_id, target)
        except PortainerError as err:
            if err.code != "not_found":
                raise
