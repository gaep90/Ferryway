# Nodes

**Nodes** lists the Docker hosts that run a Ferryway agent. Everyone sees the list; only
administrators add and remove nodes. Adding and removing nodes is described in the installation
guide: [add a node](../install.md#add-a-node-with-the-pasted-command),
[through Portainer](../install.md#add-a-node-through-portainer),
[remove a node](../install.md#remove-a-node).

The list refreshes itself every 5 seconds while the page is open.

Columns: name, status, agent (version and protocol), Docker (version and API), last contact,
actions.

## Status

| Status | Meaning |
| --- | --- |
| **Connected** | The agent's channel is open and the agent was heard from in the last 90 seconds (it sends a heartbeat every 30 seconds) |
| **Unreachable** | No open channel, or nothing heard for 90 seconds. Check that the agent container runs on the host and can reach the central's agent port. After 10 minutes an alert opens |
| **Revoked** | The node's certificate was revoked; it can no longer connect. It can now be deleted |

## Warnings next to a node

| Badge | Meaning and what to do |
| --- | --- |
| **Agent to update** | The agent speaks an older protocol version. It still works, but a later version of Ferryway may refuse it: update the agent (see [Upgrades](../install.md#upgrades)). A summary above the list counts these nodes |
| **Docker not answering** | The agent is connected but cannot talk to the Docker daemon: check that Docker runs and that the agent can reach its socket |
| **Docker too old** | Docker Engine older than 28: update Docker on the node |
| **Clock out of sync** | The node's clock differs from the central's by more than 60 seconds. Certificates depend on time: synchronise the clock (NTP) |
| **Inventory out of date** | No inventory yet, or the last one is older than 30 minutes: the list of stacks may not match the node |
| **Same Docker engine ID as another node or environment** | The host is probably a clone of another one. Ferryway does not link it to Portainer; give the clone a new engine ID |
| **Linked to Portainer** | The node's Docker engine is an environment of a registered Portainer instance |

A node does not need Portainer. Backup, restore and [migration](migration.md) work on a plain Docker
node too; there Ferryway's agent creates the stacks, and a Portainer stack that moves there is no
longer managed by Portainer.

## Inventory details

Under each node name, **Inventory details** shows:

- volumes and networks of Compose projects that have no container left. They belong to no
  stack, so no backup includes them: start their project again, or remove them if they are no
  longer needed;
- how many Ferryway containers were left out of the inventory (the agent, its service
  containers, the central);
- the warnings of the last inventory.

## When the agent sends an inventory

The agent sends the central an inventory of its node when it connects, every 10 minutes, and
when an administrator clicks **Read inventory now** on the Stacks page. Each inventory updates the
[Stacks](stacks.md) page.

## Certificates

Each node has its own client certificate, valid for 90 days and renewed automatically over the
channel, with a new key each time. If a certificate gets close to its end without being renewed,
the alert **Agent certificate not renewed** opens. Revoking a node closes its channel at once
and refuses its reconnections and its data requests.

## Deleting a node whose host was enrolled again

If the same host was enrolled again as another node, deleting the old node removes nothing and
shows no removal command: the new agent uses the same container and volume names. Do not run the
removal command on that host.
