# Recovery

What to do when the central, its database or its machine is lost, and how to get the data of a
stack back with plain restic when Ferryway itself is not available.

Parts marked **(planned)** depend on stages that are not finished yet: the destinations pages
(until they exist the central has no destination to write its catalog copy to), destinations
other than a local folder in the restore wizard, the catalog copy after every backup round, and
the layout of the backup copies. Everything else is implemented and tested.

All names and addresses below are examples (`example.test`, `/mnt/nas`).

## What you need to keep

- **The master key.** 52 characters in 13 groups of 4, shown once by the setup wizard. Keep it
  outside Ferryway: a password manager or a printed copy in a safe place. Every backup and the
  catalog copy are encrypted with keys derived from it. **Without the master key no backup can
  be read, by anyone.**
- **Access to at least one destination**: the NAS folder, SMB share, SFTP account or S3 bucket
  where Ferryway writes, with its credentials.

Try the restore once after installing Ferryway, so you know it works before you need it, but
**never point a test central at the real destinations**: a restored central is a full copy of
the production one and, once destinations are configured, it writes its own catalog copies (and
removes old versions) there. The restored catalog holds the real destinations with their
credentials, so the test machine must not be able to reach them (no NAS mount, no network route
to the SFTP or S3 servers). For the test, copy the `catalog/` folder of one destination (see
below) to a scratch folder on that spare machine, restore from that copy, check the result, then
stop and delete the test central.

## What Ferryway saves for you

On every destination, under the Ferryway folder (default `ferryway/`):

| Folder | Content | Password |
| --- | --- | --- |
| `repos/<repository-id>/` | One restic repository per stack, named by a random id so the destination learns nothing about your stacks | Derived from the master key and the repository id |
| `catalog/` | The **catalog copy**: one restic repository holding an encrypted copy of the central's whole database | Derived from the master key (catalog key) |

The catalog copy contains nodes, stacks, schedules, destinations (with their credentials,
encrypted), copies, stack definitions (encrypted), users with their password hashes and 2FA
(encrypted), settings, the audit log and the certificate authority of the agents. It does not
contain sign-in sessions or one-time enrolment tokens.

**(planned: written as soon as destinations can be added to the central.)**

- A new catalog version is written a few minutes after a configuration change (5 minutes after the
  last change, at most 30 minutes after the first one) and **(planned)** after every backup
  round. An identical catalog is not written again.
- The last 30 versions are kept; older ones are removed.
- Every copy is a full version of the catalog, audit log included, so a new version is written
  whenever anything changed, even a sign-in; versions that are exactly the same are skipped.
- **Settings → Catalog copy** (administrators) shows the last copy on each destination and why a
  copy failed, writes one at once ("Copy now") and shows the comparison with the destinations.
  The same through the API: `GET /api/v1/recovery/catalog`, `POST /api/v1/recovery/catalog/copy`.
  A failed copy is retried after 15 minutes and recorded in the audit log (`catalog.copy`) when
  it starts failing, not at every retry.
- If the catalog copy on a destination that already had one disappears (for example a folder
  that is no longer mounted), Ferryway does not silently start a new one: the copy fails with
  "the catalog copy is missing". Fix the mount; if the destination was emptied on purpose, use
  "Create a new catalog copy here".

## What to do, case by case

| What is lost | What you need | What to do |
| --- | --- | --- |
| The central's database | Master key and one destination | Install a new central, then "Restore an existing installation" |
| The central's machine | Master key and one destination | The same, on a new machine |
| A node | Another node with an agent | Restore the stack on the other node |
| Portainer | Nothing | Backups and restores go on; the definitions are in the catalog |
| The central and its catalog, but not the master key | Master key and destination access | The offline tool and plain restic (below) |
| The master key, central still running | The central | The key file is still on the central (`/data/master.key`): copy it again to a safe place. The interface never shows it a second time |
| The master key and the central | Nothing | The backups cannot be read any more |

## Rebuild the central: "Restore an existing installation"

1. Install a new central as described in the installation guide. If you can, give it the **same
   address** the agents used before (the same DNS name, or the same IP address).
2. Open the web interface. The setup wizard asks for the setup code printed in the central's log.
   Type it, then choose **Restore an existing installation** instead of continuing.
3. Type the master key (spaces, dashes and lower case do not matter) and the access to one
   destination. In this version the wizard opens a destination folder mounted in the central's
   container (kind "local folder": the folder path and the Ferryway folder inside it, default
   `ferryway`). **(planned)** SMB, SFTP, FTP and S3 destinations in the same form.
4. **Find the newest catalog.** Ferryway shows the date of the newest catalog version, the
   Ferryway version that wrote it and how many users, nodes and stacks it holds.
   - "No catalog copy was found": check the folder and the Ferryway folder name.
   - "The master key does not open the catalog": the key is not the one of this installation.
   - "Written by a newer Ferryway": install that version (or a newer one) and restore again. A
     catalog from an older version is fine: it is upgraded during the restore.
5. **Restore.** Ferryway rebuilds its database from the catalog in one step: if anything fails,
   nothing is changed and the wizard stays open. Then it writes the master key file, loads the
   certificate authority, and leaves setup mode.
6. **Sign in** with your usual user name, password and 2FA code: users come back with the
   catalog. Any admin created by an interrupted wizard on the new central is replaced.
7. **Agents.** If the central's address is the same, the agents reconnect on their own: the
   certificate authority came back with the catalog, so their certificates are still valid. If
   the address changed, run the installation command again on each node (Nodes page).
8. **Differences.** At the end Ferryway compares the catalog with what the destination holds and
   lists the differences: repositories that are missing, that do not open with the master key,
   or that the catalog does not know. The report stays available to administrators
   (`GET /api/v1/recovery/report`); `POST /api/v1/recovery/compare` runs it again.
   **(planned)** The comparison of each stack's copies (backups made after the last catalog copy,
   copies the catalog knows but the repository does not) arrives with the backup stage; until
   then that part is reported as "not checked", never as missing.

9. **Confirm that the old central is off.** A rebuilt central starts **suspended**: until an
   administrator confirms that the old central is off, no round runs (each run that comes due is
   recorded as skipped, with the reason "suspended after a recovery", and is not started late),
   no backup starts ("back up now" included), no old copy is forgotten or pruned, no integrity
   check runs (the weekly maintenance pass waits; a check by hand is refused, because a check
   may remove restic locks the old central still holds) and no catalog copy is written. This
   keeps two centrals from stopping the same stacks at the same hour or deleting each other's
   copies. Restores are possible. Work the old central had left open in the catalog is not
   resumed: queued backups end as skipped, a restore in progress ends as failed without any
   step on the nodes (check its stack, which may be stopped: the restore page offers **Start
   the stack as it is**), and a stack found running on a node a restore moved it from is
   reported but not stopped. Every
   page shows administrators a notice with the button **The old central is off**, which asks
   for a fresh two-factor code; the high alert "Central suspended after a recovery" stays open
   until then. Switch the old central off for good first (stop its containers, or keep its
   machine off), then confirm: rounds, backups, clean-up, checks and catalog copies resume.

The restore is only offered while the new central is in setup mode. If the wizard already
generated a new master key on this machine, Ferryway refuses to restore with a different one:
delete the new key file (`/data/master.key`) and restart the central first.

## Without Ferryway: the offline tool and plain restic

Every repository is a normal restic repository. With the master key, the offline tool
`ferryway-recover` ([`tools/recover`](../tools/recover/README.md)) gives the restic password of a
stack repository or of the catalog. It needs neither the central nor the network, and it reads
the master key only from a file or a pipe, never from the command line.

The commands below (steps 1 to 3) were run end to end with restic 0.20.0 and a local folder as
the destination; the copy into the volume was run with the busybox `cp` of an Alpine-based image.
For another kind of destination use the matching restic repository address (for example
`sftp:backup@nas.example.test:/srv/ferryway/...` or `s3:https://s3.example.test/bucket/...`;
see the restic documentation, "Preparing a new repository"). Run it as a user whose files
others cannot read (`umask 077`), and delete the password files at the end.

### 1. Find the repository of the stack

**With the catalog.** Get the catalog password, list the catalog versions and save the newest:

```sh
umask 077
ferryway-recover catalog-password < master.key > catalog.pass
restic -r /mnt/nas/ferryway/catalog --password-file catalog.pass snapshots --tag ferryway-catalog
restic -r /mnt/nas/ferryway/catalog --password-file catalog.pass \
  dump --tag ferryway-catalog latest /ferryway-catalog.json > catalog.json
```

`catalog.json` is the whole database as JSON (it holds password hashes and encrypted secrets:
keep it private and delete it afterwards). **(planned)** The `repositories` table maps each stack
to its repository id.

**Without the catalog.** List the repository folders: each name is a repository id.

```sh
ls /mnt/nas/ferryway/repos/
```

**(planned)** Each backup copy also holds a small description of the stack (name, node, volumes)
in `/ferryway/manifest.json`, so a repository can be recognised without the catalog:
`restic ... dump --tag fw-kind=meta latest /ferryway/manifest.json`.

### 2. Open the repository

```sh
REPO=/mnt/nas/ferryway/repos/0190f1a2-0000-7000-8000-00000000abcd
ferryway-recover repo-password --repository 0190f1a2-0000-7000-8000-00000000abcd \
  < master.key > repo.pass
restic -r $REPO --password-file repo.pass snapshots
restic -r $REPO --password-file repo.pass ls latest /data/volumes
```

### 3. Restore one volume

```sh
restic -r $REPO --password-file repo.pass restore latest --target /srv/restore \
  --include /data/volumes/app_data
```

The files land in `/srv/restore/data/volumes/app_data`. Pick an older copy by replacing `latest`
with an id from `restic snapshots`. **(planned)** The path of each volume inside a copy is fixed
by the backup stage (`/data/...`; the manifest lists it as `path_in_snapshot`).

Put the files back into the Docker volume while the stack is stopped, then start it again:

```sh
docker run --rm -v app_data:/dst -v /srv/restore/data/volumes/app_data:/src:ro \
  alpine cp -a /src/. /dst/
```

Finally remove the password files and the restored copy:

```sh
rm catalog.pass repo.pass catalog.json
rm -r /srv/restore
```

## Checks before you need them

- Keep the master key in two places, at least one of them offline.
- After the installation, run the "Without Ferryway" procedure once for one small volume.
- **(planned)** A "verify the key" function in the settings, and a reminder every six months.
