# Stacks and inventory

Ferryway protects two kinds of units, and treats them the same way:

- **Compose projects**: containers that share a Compose project label, whether started with
  `docker compose` on the node or as a Portainer stack.
- **Standalone containers**: containers started with `docker run` (or from Portainer's container
  pages) that belong to no Compose project. Each one is a unit of its own, shown as
  **Container**, with its own destination, schedules, retention and history.

In this manual "stack" means either kind.

## Inventory

Each agent sends the central an inventory of its node: when it connects, every 10 minutes and
when an administrator clicks **Read inventory now** on the Stacks page. Ferryway's own containers
(the agent, its service containers, the central) are always left out.

A stack that disappears from its node is marked **Missing**. Ferryway never deletes it by
itself: its history, copies and definitions stay. If it was removed on purpose, an administrator
can **Remove from list** on the stack page by typing its name; nothing changes on the node.

## The Stacks page

Stacks are grouped by node, with filters for the node and for present or missing stacks.
Columns: name, kind (**Compose project**, **Portainer stack** or **Container**), running and total
containers, health, definition state, and the badges **Database** and **Missing**.

## The stack page

Tabs: **Components**, **Backups**, **Retention**, **Definition** (administrators) and
**Settings**.

### Components

What the stack is made of:

- **Containers**, with state, health and restart policy. Containers started with
  `docker compose run` are listed as **One-off run**: Ferryway never stops or starts them.
- **Volumes** and **Folders (bind mounts)**, each with an **Include in backups** switch.
- **Images**, with where they come from (pulled from a registry or built locally) and an include
  switch. Leaving an image out matters only once local images are copied, a feature of a later
  version.
- **Networks**.

Volumes, folders and images are **included by default**. Containers and networks have no switch:
they are part of the definition, which is always saved. Your choices survive later inventories.

### What is never backed up

Some components are locked out, with the reason shown next to them:

- **System folders** bound into a container: `/`, `/proc`, `/sys`, `/dev`, `/run` (which holds
  the Docker socket; `/var/run` counts as `/run`), the files `/etc/localtime`, `/etc/timezone`,
  `/etc/hosts`, `/etc/hostname` and `/etc/resolv.conf`, and Docker's data directory
  (`/var/lib/docker` unless Docker is configured otherwise), with everything below them.
- **Network volumes** (NFS, CIFS/SMB, volume plugins): they are not copied, but recreated from
  the definition. Back up their data where it lives.
- **Ferryway itself**.

`/var/lib/containerd` is not a system folder: a container that binds it can have it included in
its backups. Restoring it is limited, because the folder also holds the image content that every
other container of the node uses: a restore never overwrites `/var/lib/containerd` itself. Its
copy can be restored **Into new volumes**; an **In place** restore of it, and a **Full stack on
another node** restore of a container that binds it, are refused. The same holds for a bind of a
folder below `/var/lib/containerd` or of a folder that contains it: its copy can only be
restored **Into new volumes**.

A bind folder that contains Docker's data directory (for example a bind of `/var/lib`) is
refused when the backup is prepared, before the stack is stopped: exclude it on the Components
tab.

## Stacks with nothing to copy

A stack that has no volume and no bind folder, or whose volumes and folders are all excluded,
is still part of its schedules: each backup of it is a copy that holds only its definition, marked
**Definition only**. Such a backup does not stop the stack.

- A definition-only copy can only recreate the stack on another node (**Full stack on another
  node**), and the stack is recreated **with empty volumes**. **In place** and **Into new
  volumes** are not available for it (see
  [Definition-only copies](restore.md#definition-only-copies)).
- Retention counts definition-only copies like any other copy, with one exception: while the
  newest successful copy is definition-only, the newest copy that holds data is kept too (keep
  reason **last copy with data**) and cannot be deleted by hand. Older data copies are removed
  as retention ages them: pin one you want to keep (see
  [Retention and integrity checks](retention-and-checks.md)).
- An **In place** restore of such a stack cannot make a useful safety copy: the plan shows the
  safety copy check in red and the restore can only start with the safety copy unticked (see
  [In place](restore.md#in-place)).

## Definitions

Ferryway saves how each stack is defined, so that it can be recreated, from the best source
available:

| Source | When | What is saved |
| --- | --- | --- |
| **Portainer** | The stack was created in a registered Portainer instance | Compose file, environment variables, stack type, Git origin (repository address without credentials, branch, path) |
| **Compose files on the node** | A Compose project started outside Portainer | The files named in the Compose labels, the `.env` of the project folder, env files inside it |
| **Configuration read from Docker** | Always, as a fallback; the only source for standalone containers | Full description of the containers, their networks and volumes |

The definition is read after each inventory that finds a change, and every 24 hours. A new
version is kept only when the content changes. Each copy carries the definition version it was
made with.

**Definition state** on the Stacks page and the stack page:

| State | Meaning and what to do |
| --- | --- |
| **Up to date** | The Compose files on the node match what the containers run |
| **Files newer than containers** | The Compose files or `.env` changed since the containers were created, or a service in the files has no container. Apply the change with `docker compose up -d` in the project folder, or undo it. Until then Ferryway saves the files and uses the configuration read from Docker to recreate the stack |
| **Definition moved** | A Compose file is no longer at the path the containers were started from. Start the project again from its new folder with `docker compose up -d --force-recreate` |
| **Not compared** | The comparison was not possible (the notes on the stack page say why), or the source is Portainer or Docker, where no files are compared |
| **Not read yet** | The agent has not sent the definition yet |

Ferryway compares what the containers run with the files by the Compose configuration hash, not
by file dates.

### The Definition tab (administrators)

- **Saved versions**, each with its source, state at reading, size and date.
- **View** a version and **Compare** two versions. Values that look secret are hidden in both.
  Hiding is best effort (a password under an innocent-looking name may stay visible), which is
  why even the masked view is for administrators only.
- **Read now** asks the agent for a fresh definition.
- **Show in clear** and **Download** (a zip file, in clear) need a fresh code from your
  authenticator app and are recorded in the audit log.

Definitions are stored encrypted, travel inside the encrypted repository with each copy, and
never appear in logs, alerts or notifications.

### Notes the definition may carry

The stack page explains each note; the most common are:

- Anonymous volume: the volume's name is random and changes when it is created again. Give
  it a name in the Compose file to make restores simpler.
- An `env_file` outside the project folder: such a file is not saved. Move it into the project
  folder.
- Image built locally: build folders are not saved.
- File too large: files above 1 MiB, or 2 MiB in total, are not saved.
- Compose file in a system folder: the agent never opens it, so only the configuration read
  from Docker is saved.

## Settings tab

- **Backup**: the **Downtime limit** (minutes the stack may stay stopped during a backup, 1 to
  1440, default 30), the **Health wait** (minutes to wait for the containers to become healthy
  after the restart, 1 to 60, default 5) and the safety option **Read everything again while
  stopped** (off by default). See [Backups and schedules](backups-and-schedules.md).
- **Destination**: see [Destinations](destinations.md#choose-the-destination-of-a-stack). After a
  destination change that kept the copies, the section lists the copies left on each old
  destination; an administrator can delete them there with **Delete these copies** (see
  [Delete the copies kept on an old destination](destinations.md#delete-the-copies-kept-on-an-old-destination)).
- **Contains a database**: Ferryway sets this flag when an image looks like a known database
  (PostgreSQL, MySQL, MariaDB, MongoDB, Redis and others) and, when unsure, assumes yes. You can
  force it on or off; **Reset to automatic** goes back to the detected value. Backups always stop
  the stack, whatever the flag says.
