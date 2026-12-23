# Migration

A migration moves a whole stack, with its data, from one node to another. The stack never runs
on two nodes at once: Ferryway stops it on the old node before it starts it on the new one. Only
administrators start, confirm or undo a migration; observers can follow it.

Migration works between nodes that are both in a registered Portainer (see
[Nodes](nodes.md)). For a node that is lost, use a full stack restore on another node instead
(see [Restore](restore.md)).

## Where to start

- **Migration** in the top bar (group Work): **Migrate**, then pick a stack. The page also lists
  open and past migrations.
- The stack page: **Migrate to another node** in the header.

A stack has at most one open migration. While it is open, restores and destination changes of
that stack are refused, and its backups are skipped while a step runs.

## The five steps

The migration page shows five steps: **Arrival node**, **Checks**, **Pre-copy**, **Switch**,
**Confirmation**. The panel at the top always says what is going on, where the stack runs or for how
long it has been stopped, and **What to do now**. You can leave the page while something runs: the
work goes on in Ferryway.

1. **Arrival node**: choose the node that receives the stack. A node that cannot receive it
   says why (not connected, not in a registered Portainer, agent too old, other architecture).
   Choosing a node only runs the checks.
2. **Checks**: both nodes check, without changing anything, what the migration will need:
   published ports, external networks, macvlan interfaces, images, architecture, disk space,
   names, bind folders. The stack keeps running.
   - A red row blocks the migration until it is solved; **Check again** runs the checks again.
     To use another node instead, cancel the migration and start a new one.
   - A yellow row needs your confirmation (for example an image that must be copied because the
     new node cannot download it, or a database stack whose last cold copy is old).
   - When a macvlan network's interface has another name on the new node, choose it in the list.
     **Choose another interface** takes the choice back. Once the pre-copy has created the network
     on the chosen interface it is too late for that: cancel the migration, remove what was
     prepared on the new node, then try again.
   - Volumes and folders excluded from the backups are copied anyway: the stack needs them on the
     new node. Without a database, the pre-copy copies them while the stack runs. With a database,
     their first copy is made at the switch, while the stack is stopped: if one is large, the check
     says how much is missing. Include it in the backups for one backup, or raise the stack's
     maximum downtime.
   - A stack that is stopped can be migrated: a yellow row says so, and it is started on the new
     node at the switch.
   - The checks that are fine are folded in one line.
3. **Pre-copy** (simple confirmation): with the stack still running, Ferryway creates the
   volumes and networks on the new node and fills the volumes from the latest copy. For a stack
   without a database, a copy older than 24 hours is replaced by a new one made while it runs. A
   stack with a database is copied only while stopped: its last backup is used, however old, and
   if there is none a normal backup is made first (the stack stops for the time of the copy).
   Images built locally are saved in the stack's repository and loaded on the new node. If a
   volume or a folder is added to the stack afterwards, a yellow row asks for a new pre-copy.
4. **Switch** (typed stack name and confirmation code): the stack is stopped on the old node
   and its restart policy is set to "no", so a reboot of that node does not start it again. A
   short final cold copy carries the last changes to the new node, the fixed macvlan addresses
   are checked, the stack is created on the new node (through Portainer when possible) and its
   health is checked. The stack is down from the stop until it is healthy on the new node. If a
   device answers on one of the fixed addresses, the switch is undone. Then the stack belongs to
   the new node in Ferryway: rounds, copies and history follow it, in the same repository. The
   page shows the downtime and a reminder for your reverse proxy with the old and new addresses.
5. **Confirmation**: the old stack stays stopped and intact on the old node until you confirm.
   **Confirm and clean up {old node}** (typed name and code) removes the old Portainer stack,
   containers, volumes and the project's networks there. Bind folders, external networks and
   images are kept and listed. After 7 days without a confirmation Ferryway sends a reminder.
   While it waits, a start of the old stack by hand is undone: Ferryway stops it again on the old
   node and sends an alert.

The stack's maximum downtime (stack settings) counts from the stop to the end of the final copy.
If the final copy takes longer, the switch is undone. What comes after the final copy is not in
that limit: all the data on the new node is read again and compared with the copy, then the stack
is created and must become healthy. For a large stack this can take longer than the copy itself.
The page shows how long the same step took in the pre-copy, as an estimate.

## When the switch fails

If a step of the switch fails before the stack moves in the catalog, Ferryway undoes it by
itself: it stops and removes what it created on the new node, then starts the stack again on the
old node with its previous restart policies, and sends a **Migration rolled back** alert. The
volumes already filled on the new node stay there, so a new attempt is faster.

If the stack does not become healthy again on the old node, the page says so and offers **Start
the stack on {old node}**; no new switch is possible until it runs there. If the old node is not
connected at that moment, the start waits for it for up to 12 hours, with an alert.

Ferryway also undoes the switch when the final copy could not read every file: a restore of that
copy would delete those files on the new node.

### Rollback failed

Sometimes Ferryway cannot be sure that the stack will not run on the new node, so it does not
start the old one: it stays stopped there. The page then says **Rollback failed** and an alert is
sent. This
happens when:

- the stop on the new node failed, or its outcome is unknown;
- Portainer was still deploying the stack on the new node when the wait ended (Portainer may
  start it later), or did not delete it;
- something of the stack still runs on the new node;
- an administrator closed the stop on the old node whose outcome was unknown.

What you can do:

- **Stop it again on {new node}**: stops the stack's containers there and sets their restart
  policy to "no".
- **Start the stack on {old node}** (typed name and code): allowed only when the new node
  answers, nothing of the stack runs there, and every container of it there has the restart
  policy "no" (`always` starts again when Docker restarts, even after a manual stop;
  `unless-stopped` and `on-failure` restart a container that crashes). While the central is
  held after a recovery, set the policy by hand on that node. After
  a create through Portainer, Portainer must also say that it no longer deploys the stack. The
  migration stays **Rollback failed** until the start is healthy.
- **Restart on {old node} without {new node}** (typed name and code): when the new node is lost,
  see [When the new node is lost](#when-the-new-node-is-lost).

## Going back

Until you confirm, **Back to {old node}** (typed name and code) moves the stack back. **Bring the
data written on {new node} back to {old node} too** is ticked by default:

1. the stack is stopped on the new node;
2. a final cold copy of its data is made there, within the stack's maximum downtime;
3. the data is written on the old node: files changed or deleted on the new node since the switch
   change or go there too;
4. the stack starts on the old node, with the restart policies it had.

The stack is down for all of these steps. If one of them fails, the stack starts again on the new
node, whose data was not touched, and you can try again. When the failure came while the data was
being written, the old node has only part of it: the next return must bring the data back, and
the box cannot be unticked.

Without the tick, the old stack starts with its data as it was at the switch. What was written on
the new node since then stays only in the stopped stack there.

If the stack does not come up again on the new node after a failed return, the page offers
**Start the stack on {new node}**.

The stack on the new node stays stopped and intact. **Remove what was left on {new node}**
(typed name and code) deletes its Portainer stack, containers and volumes there. When Portainer does
not delete its stack, nothing is removed and the page says why; when the node now belongs to another
Portainer, delete the stack in the previous one by hand.

## When a node is lost

### When the new node is lost

A new node counts as lost when it was revoked or deleted, or has not answered for more than a day.
If it can come back, wait for it: no data is lost. If it cannot, **Restart on {old node} without
{new node}** (typed name and code) starts the old stack again:

- with its data as it was at the switch. What was written on the new node since then is not on
  the old one; if the stack was backed up after the switch, restore that copy once the stack is
  back;
- the new node must not come back with the stack running. As soon as it connects, Ferryway stops
  the stack there, but until then it could run on both nodes. A node that was revoked or deleted
  cannot connect: stop the stack there by hand before you use the node again.

### When the old node is lost

**Close without cleaning up** (typed name and code) appears when the old node was revoked or
deleted, or has not answered for more than a day. The migration ends, the stack stays on the new
node and nothing on the old one is touched. If the old node comes back, remove the old copy by
hand.

## Cancelling and retrying

- **Cancel the migration** is possible before the switch, and during the switch from the stop
  until the data are written and the addresses checked (the switch is then undone). After the
  stack was created on the new node it is not.
- What a cancelled or failed migration prepared on the new node (volumes, networks, images, bind
  folders) is listed; **Remove what was prepared on {new node}** removes the volumes and the
  networks. Images and bind folders are removed by hand.
- **Try again on {new node}** starts a new migration with the same node and choices; **Choose
  another node** starts from the first step.
- A migration with no action for 30 days, or checks not followed by a pre-copy within 24 hours,
  is cancelled by itself.

## Copies made by a migration

- A hot copy serves only as a pre-copy: it is marked as such, is never offered for a restore and
  is forgotten when the migration ends.
- The final cold copy is a normal copy of the stack once you confirm.
- Copies of local images are kept while the stack uses the image.

## After a recovery of the central

While a central rebuilt from a catalog copy is held (see [Catalog copy and recovery](recovery.md)),
every migration action is refused except **Start the stack on {old node}**.
