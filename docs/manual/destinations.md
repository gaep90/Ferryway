# Destinations and repositories

A **destination** is where backups are stored. You can register several; each stack uses exactly
as its main one, and its **repository** (an encrypted restic archive) lives there. A stack may also
have a [second destination](#a-second-destination). Only the central reads
and writes destinations, and only the central knows their credentials: nodes never see them.

Everyone sees the **Destinations** page; only administrators add or change destinations.

## Kinds

| Kind | What you enter | Notes |
| --- | --- | --- |
| **Local folder** | Path in the central container | The folder must be bound into the `app` container first ([installation guide](../install.md#local-folders-as-destinations)) |
| **NFS share** | Server, shared folder as the server names it (`/volume1/backup`); optional user and group ID | Nothing to mount, see [below](#nfs-shares) |
| **SMB share** | Server, port (default 445), user, optional domain, share, password | |
| **SFTP** | Server, port (default 22), user, password or private key (PEM or OpenSSH format, without passphrase) | The server's host key must be confirmed (see below) |
| **FTP / FTPS** | Server, port (default 21, or 990 for implicit FTPS), user, password, encryption | **FTPS, explicit** is the default and the recommended choice. Optional: your own certificate authority, "TLS 1.2 only" |
| **S3 (Garage, MinIO, cloud)** | Provider, endpoint (empty for AWS), region, bucket, access key ID, secret access key | Path-style addresses are on by default (Garage and MinIO need them) |

Every destination also has a **Name** (up to 64 characters, unique) and a **Folder**: the folder
inside the destination where Ferryway keeps its data, `ferryway` unless you change it.

Plain transports are possible but marked: **Plain FTP, no encryption** and an S3 endpoint with
`http://` send the password or keys and the backup data in clear over the network. The data is
still encrypted by restic, but the credentials are not. Use them only on a network you fully
trust.

## NFS shares

The central speaks NFS by itself (version 3, or 4 when the server offers only that): the share is
not mounted on the host, and the container needs no extra privilege. On the NAS:

- allow **read and write** to the IP address of the host the central runs on;
- the files are written as user and group `10001`. Either map all users to one that can write
  (on Synology, *Squash: Map all users to admin*), or make `10001` the owner of the folder, or
  enter the owner's user and group ID in the form;
- if the connection is still refused, allow connections from non-privileged ports (`insecure` in
  a Linux `/etc/exports`).

NFS has no password and no encryption: the server trusts the IP address. The backups themselves
are encrypted by restic. Kerberos is not supported.

## Add a destination

1. **Destinations → Add destination**, choose the type and fill in the form.
2. Click **Test**. The test runs these steps and shows each result:
   - **Server host key** (SFTP): the server's key is shown with its fingerprint. Compare it with
     the fingerprint of your server (`ssh-keygen -lf` on the server) and tick **I checked the
     fingerprint: trust this key**. From then on Ferryway accepts only that key.
   - **Connect and sign in**.
   - **Write, read and delete a test file**.
   - **Free space**, when the destination reports it.
   - **Existing Ferryway data**: a warning if the folder already holds Ferryway data (another
     installation, or a central being rebuilt). Make sure this is what you want.
3. Click **Save**. Saving is possible only after a passing test.

Credentials are stored encrypted and never shown again. When you edit a destination, leave a
secret field empty to keep the stored value. If you change the server or its encryption, you must
enter the password or keys again: stored secrets are sent only to the server they were entered
for.

If an SFTP server was installed again and shows a new key, open **Edit** and click **Forget this
key and test again**: enter the password or private key, run the test, compare the new fingerprint
and trust it, then save.

## The destination list

For each destination: type, folder, free space (when the destination reports it), number of
repositories, last test, and its state:

| State | Meaning |
| --- | --- |
| **Working** | The last test passed and the data service runs |
| **Failing** | The destination cannot be reached or refused a write: backups to it fail before the stack is stopped |
| **Disabled** | Turned off by an administrator: no backup can reach it |

The **data service** is the `rclone serve restic` process the central runs for each destination
(**Data service running**, **starting** or **stopped**). Saving changes to a destination restarts
it.

**Almost full** is shown when less than 10 % or less than 5 GiB is free. A backup is refused
before the stack is stopped when the destination has less than 1 GiB free.

Actions: **Test**, **Edit**, **Disable** / **Enable** (enabling runs the test again),
**Repositories**, **Delete**, and **Remove from catalog**, only while the destination is disabled.
Deleting and removing from the catalog ask for a fresh code and for the destination name, typed.

A destination can be deleted when no stack uses it and no copy is left on it, also when it once
held copies that were moved away or removed: its empty repositories are removed from Ferryway
with it. While it still holds copies (also copies to be forgotten, missing ones, or unknown
snapshots not deleted yet) the delete is refused; **Disable** it instead, delete the copies a
destination change left there (see
[Delete the copies kept on an old destination](#delete-the-copies-kept-on-an-old-destination)),
or, when it can no longer be reached, disable it, then remove it from the catalog (below).
While work still uses it (a move from or to it, a backup, a restore, maintenance) the
delete is refused too: try again when it has finished. Deleting a destination never deletes the
data on it; the history of its removed copies goes with it, the audit log keeps the delete.

### Remove an unreachable destination from the catalog

For a destination that will not come back, for example a NAS taken out of service, **Remove
from catalog** makes Ferryway forget it in one step: every copy it lists there (also pinned copies,
copies chosen for removal and missing ones), the snapshots it found there without
knowing them, its repositories, and then the destination itself. Nothing on the destination is
read or deleted: the files stay where they are, but those copies can no longer be restored from
Ferryway. This cannot be undone. Its open alerts (integrity check, unknown copies, almost full,
catalog copy) close as gone, and the audit log records who removed it and how many copies were
forgotten.

- Only administrators see the button, and only while the destination is **Disabled**. A
  destination whose connection fails (**Failing**) must be disabled by hand first: use
  **Disable**, which works also while copies remain on it (not while a backup, restore or
  other operation is using it), then **Remove from catalog**.
- A destination that works is better emptied by moving its copies or by retention, which also
  deletes the files.
- Type the destination name, then a fresh code.
- No stack may still use the destination: choose another destination for those stacks first
  (with copies, choose **Keep them on**: the copies stay on the old destination and are
  forgotten with it).
- No work may use it: a destination change from or to it, a backup, a restore, maintenance.
  A backup whose outcome is unknown counts as work: close it from its operation page first.

## Repositories

A stack has one repository on each destination it has used, in
`<folder>/repos/<repository-id>`: usually just one, on its current destination; more after its
destination was changed and the copies were kept on the old one. The id is random, so the
destination learns nothing about your stacks. The catalog copy lives next to them
in `<folder>/catalog` (see [Catalog copy and recovery](recovery.md)).

**Repositories** on a destination lists them with the stack, node, path, status and last check:

| Status | Meaning |
| --- | --- |
| **Ready** | The repository exists and opens with its password |
| **Missing** | The repository is not found at the destination. Ferryway does not create it again by itself: check the mount, folder and server |
| **Password does not match** | The repository does not open with the password derived from the master key: the folder may hold another installation's data |
| **Unreachable** | The destination did not answer |
| **Check failed** | The last integrity check found a problem (see [Retention and integrity checks](retention-and-checks.md)) |

The maintenance of the repositories (last check, last prune, unknown copies) is shown on the
same page, below the destinations: see
[Retention and integrity checks](retention-and-checks.md#the-maintenance-panel-on-the-destinations-page).

## Choose the destination of a stack

On the stack page, tab **Settings**, section **Destination**: choose a destination and click
**Save destination**. A stack without a destination cannot be backed up. The repository is
created with the first backup, or at once with **Create the repository now**.

## A second destination

A second destination keeps another copy of every backup, for the day the first one is lost. It is
chosen stack by stack: the same destination can be the main one for a stack and the second for
another. On the stack page, tab **Settings**, section **Second destination**: choose it and click
**Add**. No stack has one until you choose it.

- The central copies each backup there after the stack is running again, so the stop does not get
  longer. No new copy starts while a scheduled run is in progress, and one stack is copied at a time.
- When a schedule sends the backups of the stack to a destination of its own, those are copied to the
  second one too. The two cannot be the same.
- The copies the stack already has go there too, newest first. Copies made for a migration do not.
- The stack's retention rules apply there on their own, and a pin holds in both places. A copy that
  retention removed there is not written again.
- The list of copies shows one line per backup, with the other destination below the first.
- When a try fails, the section says why. Ferryway tries again after 15 minutes, then after an
  hour, then every 6 hours. If a copy has been missing there for a day, the alert **Second copy
  missing** opens; it closes when nothing is missing.
- The second destination has a repository of its own, with its own password: the
  [integrity checks](retention-and-checks.md) cover it like any other.

**Remove** stops the copies. Those already there stay in the list and can be restored; you can
delete them as described [below](#delete-the-copies-kept-on-an-old-destination).

### When the main destination is lost

- **One stack:** section **Second destination**, **Make it the main one**. Ferryway first lists the
  copies that are only on the main destination, then asks for the stack name and a step-up code.
- **Every stack on it:** on the **Destinations** page, the lost destination (failing or disabled)
  has **Switch stacks to their second destination**. Type its name and give a step-up code. Stacks
  without a second destination, or with no copy there yet, stay where they are and are named.

Nothing is read from or deleted on the old destination, and the next backups go to the new one. The
stack then has no second destination until you choose one. If the old destination comes back you
can choose it as the second: only the copies it lacks are written.

## Change the destination of a stack that already has copies

You can move a stack to another destination even when it already has copies on its current
one. Choose the new destination and Ferryway asks, every time, what happens to the copies on
the old one (neither option is chosen beforehand):

- **Move them to** the new destination: Ferryway copies them there with restic, reads back
  every copied snapshot, and only then removes them from the old destination. Click **Move
  stack and copies**, type the stack name and give a fresh code from your authenticator app.
  The move runs as an operation of type **Destination change** on the **Activity** page, with
  the steps **Preparation**, **Copy**, **Verification**, **Switch** and **Removal of the old
  copies**.
- **Keep them on** the old destination, then **Change destination**: they stay in the stack's
  list of copies, with their destination, and can still be restored from there. Retention
  still applies to them on that destination, but it always keeps the most recent and the last
  successful copy there, so it never empties that destination. No code is asked: nothing is
  deleted. An **In place** restore of a kept copy makes its safety copy on the stack's current
  destination. The section then lists the copies kept on each old destination, with a
  **Delete these copies** button (see below).

While a move runs, backups of the stack wait and a restore of the stack cannot start. A move is
refused while a scheduled run is in progress, while a backup of the stack is still queued for its current
destination, while a restore uses one of the copies, while another operation holds one of the
two repositories, and while the central waits for the confirmation after a recovery (see
[Catalog copy and recovery](recovery.md)). Only the copies on the stack's current destination move; copies kept earlier on
another destination stay where they are. A refused move leaves nothing behind on the new
destination.

While a restore of the stack is in progress, **Change destination** (keeping the copies) and
**Save destination** (a stack with no copies) are refused: change the destination when the
restore has finished.

A move can be cancelled until the **Switch** step: a cancel (or a failure) before that point
removes what was already copied to the new destination and changes nothing on the old one.
Once the switch is done the move can no longer be cancelled: only the removal of the old copies
is left. If the old copies cannot be removed at once (for example the old destination is down),
the next maintenance of that destination removes them.

New backups go to the new destination from then on. Once no copy is left on the old
destination and no stack uses it, it can be deleted (see
[The destination list](#the-destination-list)).

### Delete the copies kept on an old destination

Retention never empties an old destination: it keeps the most recent copy there. To remove the
copies kept there (for example to delete the destination), an administrator uses **Delete
these copies** next to that destination in the stack's **Destination** section, types the
stack name and confirms with a step-up code. Every copy of the stack on that destination is
removed, the most recent one too, and can no longer be restored; copies the repository there no
longer lists (missing) are cleared from the list as well. Copies on the stack's current
destination are never touched.

It runs as an operation of type **Cleanup** on the **Activity** page, with the steps
**Cleanup** (the copies are removed) and **Prune** (their space is freed). When the prune cannot
run now, the space is freed later: by the next maintenance of the old destination, or, when its
repository is marked **to verify** (a check found errors, or a copy was missing), by a later
maintenance once a check passes. The step says which. If you delete the destination before
then, the space stays used on its storage. It is recorded in the audit log.

If the cleanup stops halfway (the central restarted, or the old destination stopped answering),
the copies it had started on stay listed next to the old destination: use **Delete these
copies** again to finish.

It is refused while a copy there is pinned (unpin it first), while a restore uses one of them,
while the details of one of them are still being written, while a destination change of the
stack is in progress, while anything else uses the stack's repository on that destination (a
backup, a restore, maintenance, an operation with an unknown outcome), while the old
destination is disabled or cannot be reached, and while the central waits for the confirmation
after a recovery. A refused request leaves the step-up code unused.

When nothing else is left on the old destination and no stack uses it, it can be deleted (see
[The destination list](#the-destination-list)). An old destination that can no longer be
reached cannot be cleaned this way: disable it first, then remove it from the catalog (see
[Remove an unreachable destination from the catalog](#remove-an-unreachable-destination-from-the-catalog)).
If you would rather keep the copies, move them instead: change the stack's destination back to the old one choosing **Keep them on**, then
change it again to the newer destination choosing **Move them to**.
