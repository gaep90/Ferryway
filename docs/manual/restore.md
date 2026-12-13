# Restore

A guided restore puts a copy of a stack back. Every step is checked before anything changes on a
node, and only administrators can restore. Observers can follow restores on the **Restore** page.

## Where to start

- **Restore** in the sidebar: **Choose a stack to restore**. The page also lists every restore
  with its mode, copy, target node and state.
- The stack page, tab **Backups**: **Restore this stack**, or **Restore** next to a copy.

## The three modes

| Mode | What happens | Needs |
| --- | --- | --- |
| **In place** | The stack is stopped, its volumes and folders are overwritten with the copy, and it is started again. A safety copy of the current data is made first | The stack's node connected |
| **Into new volumes** | The data goes into new volumes on a node you choose. The stack is not touched; you mount the new volumes where you need them | A connected node |
| **Full stack on another node** | The stack is recreated on another node with its data. It stays the same stack: it keeps its repository, copies, rounds and history | Another connected node |

## The wizard

The wizard has five steps: **Copy**, **Mode**, **Target**, **Checks**, **Confirm**.

1. **Copy**: choose a copy. Incomplete copies and copies whose metadata is still pending are
   marked; a full stack restore needs the metadata.
2. **Mode**: one of the three above. A mode that is not possible now says why.
3. **Target**:
   - **In place**: choose what to restore (volumes and bind folders). A volume missing on the
     node can be created.
   - **Into new volumes**: the node and a **New volume name** for each volume (letters, digits,
     `_`, `.`, `-`).
   - **Full stack on another node**: the node, and how the stack will be recreated (see
     [Recreating the stack](#recreating-the-stack)).
4. **Checks**: the central asks the nodes to check everything the restore will do, without
   writing anything. Each result is:
   - **OK**;
   - **Needs your confirmation**: tick **I accept this warning** (for example targets that are
     not empty and will be overwritten, an image that differs from the one the copy recorded,
     ports already published on the node, a different processor architecture);
   - **Blocks the start**: fix the cause and **Check again** (for example the copy is gone, the
     repository cannot be used, another restore of the stack is open, a backup of the stack has
     an unknown outcome, the node is not connected, a volume name is taken).

   Results older than 30 minutes must be checked again before starting.
5. **Confirm**: **What will happen** lists every step in plain words. Then **Start the restore**.
   **In place** and **Full stack on another node** ask you to type the stack name and a fresh
   code from your authenticator app. **Into new volumes** asks for neither.

While a restore of a stack is open, backup rounds skip that stack (reason: a restore was in
progress), and a waiting backup of it is skipped too.

## In place

1. **Safety copy**: a normal backup of the current data, kept for 14 days (kind **Before a
   restore**). It is on by default. To skip it, untick **Make a safety copy of the current data
   first** and tick **I understand the current data cannot be recovered after the restore**.
   If the safety copy fails, the restore stops before anything is written.
2. **Stop**: the stack is stopped and its restart policy is set to "no", so that a node reboot
   cannot start containers on half-written data.
3. **Data**: the volumes and folders are overwritten with the copy. The node refuses to write
   into a bind folder that holds device files or setuid/setgid files, before writing anything.
4. **Start**: the stack is started again with its previous restart policies, and Ferryway waits
   until it is healthy.

If the write fails partway, the stack is started again anyway, on partly restored data. The
restore ends **Failed**, the page says that the volumes may be partly restored, and offers
**Restore the safety copy** and **Retry**. The high-severity alert **Restore failed partway
through the write** opens; it stays open until a later **In place** or **Full stack on another
node** restore of the stack succeeds. If the stack is not healthy after a restore, the critical
alert **Stack not running after an operation** opens.

## Into new volumes

New volumes are created on the chosen node and filled with the copy. Nothing else is touched.
The restore page lists what was created. Mount the new volumes in a container of your choice to
reach the files. Ferryway never deletes them: remove them by hand when you are done.

## Full stack on another node

1. **Origin**: if the original node is reachable and the stack runs there, Ferryway stops it and
   sets its restart policy to "no" (also when it is already stopped), so it cannot run on two
   nodes at once. Data written since the copy is not carried over. If the original node cannot
   be reached, the stack there is not stopped: **do not start it there again**.
2. **Volumes and networks**, **Images**: networks and volumes are created on the new node, and
   the images are pulled.
3. **Data**: the copy is written there.
4. **Recreate**: the stack is recreated and Ferryway waits until it is healthy.
5. **Move to the new node**: the stack now belongs to the new node, with the same repository,
   copies, rounds and history. Its next backup runs there, into the same repository.

If the recreated stack does not come up healthy, it is stopped and the original stack is started
again (**Rollback**). If the stop on the new node cannot be confirmed, the rollback does not
start the original: the stack stays down on both nodes and the page explains what to do. **Start
the stack as it is** (a fresh code) then starts it on its current node.

The rollback is also blocked when the stack was created through Portainer and Portainer has
still not reported the outcome of the deployment at the end of the wait (the stack's **Health
wait**, at least 5 minutes). Ferryway cannot tell whether the containers will start on the new
node, so it does not start the original stack again: the stack may still come up on the new
node. Check the new node and Portainer before you start anything.

**Left on the original node.** After a successful move, the old containers and volumes stay on
the original node, stopped, with restart policy "no". If they are started again, Ferryway stops
them and sends the notice **Stack running on the node it left**. The same notice is sent for
containers that a failed restore left stopped on the new node. The restore page lists them under
**Left on the original node**, the stack page under **Left on another node**; remove them by hand (or in Portainer) when
you no longer need them, then **Forget** them in Ferryway.

If a reverse proxy pointed at the original node, point it at the new one: the restore page reminds
you.

### Recreating the stack

How the stack is recreated depends on the new node:

- **Created through Portainer**: when the new node is linked to a registered, reachable Portainer
  instance and the saved definition can be expressed as a Portainer stack. The stack then appears
  in Portainer and is linked to it.
- **Recreated by Ferryway from the Compose files**: when the copy holds complete Compose files
  that pass the checks.
- **Recreated by Ferryway from the Docker description**: otherwise, from the container
  description saved with the copy.

When Portainer cannot take the definition, the wizard says why and Ferryway recreates the stack
itself. You can also choose **Recreate with Ferryway instead**.

If Portainer does not answer during the restore, the data is restored and the stack is created
as soon as Portainer answers: Ferryway tries every 2 minutes for 24 hours (**Try now** tries at
once). After 24 hours the original stack is started again.

Once the request to create the stack has gone to Portainer, the restore can no longer be
cancelled: Portainer may already be starting the containers.

A definition that asks for host-level access (for example containers sharing the namespaces of
containers outside the stack, or custom security profiles) is not recreated: the check blocks the
start. Download the definition from the stack page and recreate the stack by hand.

Images are pulled on the new node. Images built locally are not copied in this version: load them
on the node by hand, then **Check again**.

## Progress and actions

The restore page shows the steps, the operations sent to the nodes, the downtime, and the
actions that fit the situation:

| Action | When |
| --- | --- |
| **Cancel the restore** | Before the point of no return; never once the stack has been sent to Portainer for creation |
| **Restore the safety copy** | After an in-place restore |
| **Retry** | After a failure |
| **Try now** / **Recreate with Ferryway instead** | While waiting for Portainer |
| **Start the stack as it is** | When the stack was left down (fresh code) |
| **Close as failed** | For a node operation whose outcome stays unknown (typed stack name and a fresh code) |

## Restoring without Ferryway

Every repository is a standard restic repository. If the central is gone, see
[Catalog copy and recovery](recovery.md) to rebuild it, or to open a repository with plain restic
and the offline tool.
