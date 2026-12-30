# Nodes

**Nodes** lists the Docker hosts that run a Ferryway agent. Everyone sees the list; only
administrators add and remove nodes. Adding and removing nodes is described in the installation
guide: [add a node](../install.md#add-a-node-with-the-pasted-command),
[through Portainer](../install.md#add-a-node-through-portainer),
[remove a node](../install.md#remove-a-node).

The list refreshes itself every 5 seconds while the page is open.

Columns: name, status, agent (version and protocol), Docker (version and API), last contact,
actions.

## Nodes outside the network

When you add a node, say where it is. **In the same network as Ferryway** uses the address for agents
of the setup. **Outside the network** uses a second address, with a public name and a port of its own
(443 unless you change it), asked the first time and checked at once:

| Check | Meaning and what to do |
| --- | --- |
| **Ferryway answers** | The connection works |
| **The name is not in the DNS yet** | Add the name, then check again |
| **It does not answer from here** | The check starts from the central, and some routers do not let through calls from inside to their own public address: it may still work from outside |
| **Another service answers** | Something on the way opens the TLS connection, or the name leads elsewhere. The agent would refuse it |

The agent always calls the central, so the node needs no open port. What is in front of Ferryway must
pass the connection on without opening it: see
[port 443 shared with other sites](../install.md#nodes-outside-the-network). While nodes use the public
address it cannot be changed: their agents keep the one they were installed with.

**Upload limit of the backups**: open **Details** under the name of the node (administrators) and
write how many megabits per second its backups may send. Empty means no limit. It applies from the
next backup.

If the line drops during a backup, the copy goes on when it comes back within a few minutes;
otherwise the backup fails. The agent starts the stack again in every case, also with no line.

## Status

| Status | Meaning |
| --- | --- |
| **Connected** | The agent's channel is open and the agent was heard from in the last 90 seconds (it sends a heartbeat every 30 seconds) |
| **Unreachable** | No open channel, or nothing heard for 90 seconds. Check that the agent container runs on the host and can reach the central's agent port. After 10 minutes an alert opens |
| **Revoked** | The node's certificate was revoked; it can no longer connect. It can now be deleted |

## Warnings next to a node

| Badge | Meaning and what to do |
| --- | --- |
| **Agent to update** | The agent speaks an older protocol version. It still works, but a later version of Ferryway may refuse it: see [Agent updates](#agent-updates). A summary above the list counts these nodes |
| **Docker not answering** | The agent is connected but cannot talk to the Docker daemon: check that Docker runs and that the agent can reach its socket |
| **Docker too old** | Docker Engine older than 28: update Docker on the node |
| **Clock out of sync** | The node's clock differs from the central's by more than 60 seconds. Certificates depend on time: synchronise the clock (NTP) |
| **Inventory out of date** | No inventory yet, or the last one is older than 30 minutes: the list of stacks may not match the node |
| **Same Docker engine ID as another node or environment** | The host is probably a clone of another one. Ferryway does not link it to Portainer; give the clone a new engine ID |
| **Linked to Portainer** | The node's Docker engine is an environment of a registered Portainer instance |

A node does not need Portainer. Backup, restore and [migration](migration.md) work on a plain Docker
node too; there Ferryway's agent creates the stacks, and a Portainer stack that moves there is no
longer managed by Portainer.

## Agent updates

After an update of the central, the agents of its nodes update by themselves, with or without
Portainer: one node at a time, never during a scheduled run, a backup, a restore or the maintenance.

1. The node downloads the new image (**Nodes → Agent updates** shows its name). A published
   central uses the agent of its own version, unless you chose another image.
2. A small Ferryway container on the node stops the old agent and starts the new one with the same
   options, volumes and networks. Your stacks are not touched.
3. If the new agent does not connect to the central within three minutes, the old one comes back.

| On the Nodes page | Meaning and what to do |
| --- | --- |
| **Will update by itself** | Its turn has not come yet. **Update agent** starts it now |
| **Updating** | The node is reserved until the update ends |
| **Update failed** | The reason is below. The agent that is left works. After a new agent that did not work, the automatic updates of the other nodes stop until one succeeds: solve it, then **Update agent** |
| **Update by hand** | Agents up to 0.2.0 do not know updates: see [Upgrades](../install.md#upgrades) |

The event **Agent needs an update** warns when someone has to act. **Nodes → Agent updates**
switches the automatic updates off.

An agent is updated by hand when it runs with `--rm`, reaches Docker other than through
`/var/run/docker.sock`, or comes from another registry or image name than the one in the settings.
If you start the agent from your own Compose file, change the image there too: the next
`docker compose up` would bring the old version back.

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
