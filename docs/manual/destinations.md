# Destinations and repositories

A **destination** is where backups are stored. You can register several; each stack uses exactly
one, and its **repository** (an encrypted restic archive) lives there. Only the central reads
and writes destinations, and only the central knows their credentials: nodes never see them.

Everyone sees the **Destinations** page; only administrators add or change destinations.

## Kinds

| Kind | What you enter | Notes |
| --- | --- | --- |
| **Local folder or NFS** | Path in the central container | The folder must be bound into the `app` container first ([installation guide](../install.md#local-folders-and-nfs-shares-as-destinations)). For NFS, mount the share on the host and bind the mount point |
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
3. Click **Save** and confirm with a fresh code from your authenticator app. Saving is possible
   only after a passing test.

Credentials are stored encrypted and never shown again. When you edit a destination, leave a
secret field empty to keep the stored value. If you change the server or its encryption, you must
enter the password or keys again: stored secrets are sent only to the server they were entered
for.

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
**Repositories**, **Delete**. Changing, disabling and deleting ask for a fresh code; deleting also
asks you to type the destination name.

A destination cannot be deleted while stacks use it, nor while it holds repositories. Deleting a
destination never deletes the data on it.

## Repositories

Each stack has one repository on its destination, in `<folder>/repos/<repository-id>`. The id is
random, so the destination learns nothing about your stacks. The catalog copy lives next to them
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

## Change the destination of a stack that already has copies

You can move a stack to another destination even when it already has copies. Each time, you
choose what happens to the copies already made:

- move them to the new destination: Ferryway copies them there with restic, verifies them,
  and only then removes them from the old destination; or
- leave them on the old destination, where they stay listed and can still be restored.

A move can be cancelled until the copies are switched over to the new destination; a cancel
before that point removes what was already copied there and leaves the stack as it was. Once the
switch is done the move can no longer be cancelled: it goes on to remove the old copies.

New backups go to the new destination from then on. While copies stay on the old destination,
that destination cannot be deleted.
