# Catalog copy and recovery

What to do when the central, its database or its machine is lost, and how to get the data of a
stack back with plain restic when Ferryway itself is not available.

All names and paths below are examples (`example.test`, `/mnt/nas`).

## What you need to keep

- **The master key.** 52 letters and digits in 13 groups of 4, shown once by the setup wizard.
  Keep it outside Ferryway: a password manager, or a printed copy in a safe place, ideally both.
  Every backup and the catalog copy are encrypted with keys derived from it. **Without the master
  key no backup can be read, by anyone.**
- **Access to at least one destination**: the NAS folder, SMB share, SFTP or FTP account or S3
  bucket where Ferryway writes, with its credentials.

## What Ferryway saves for you

On every destination, under the Ferryway folder (default `ferryway/`):

| Folder | Content | Password |
| --- | --- | --- |
| `repos/<repository-id>/` | One restic repository per stack (and per destination the stack has used), named by a random id so the destination learns nothing about your stacks | Derived from the master key and the repository id |
| `catalog/` | The **catalog copy**: one restic repository holding encrypted copies of the central's whole database | Derived from the master key |
| `portainer/<instance-id>/` | One restic repository per Portainer instance, with the copies of its configuration as Portainer encrypted them | Derived from the master key and the instance id; the file inside has a second password, derived too |

The catalog copy contains nodes, stacks, schedules, destinations (with their credentials,
encrypted), copies, stack definitions (encrypted), users with their password hashes and
two-factor secrets (encrypted), settings, the audit log and the certificate authority of the
agents. It does not contain sign-in sessions or one-time enrolment tokens.

Each copy of a stack in its repository also holds, next to the data, the stack's definition and a
small manifest (stack, node, what was copied), so a repository can be understood without the
catalog.

### When the catalog copy is written

- A few minutes after a configuration change (5 minutes after the last change, at most 30
  minutes after the first one), and after every scheduled run. An identical catalog is not
  written again.
- To every enabled destination. The last 30 versions are kept on each; older ones are removed.
- A failed copy is tried again after 15 minutes, and the alert **Catalog copy failed** opens.
- If the catalog copy on a destination that already had one disappears (for example a folder
  that is no longer mounted), Ferryway does not silently start a new one: the copy fails with "the
  catalog copy is missing". Fix the mount; if the destination was emptied on purpose, use
  **Create a new catalog copy here**.

**Data protection → Catalog copy** (administrators) shows the last copy on each destination and why a
copy failed, writes one at once (**Copy now**), and shows the last comparison between the catalog
and the destinations (**Compare again**).

## What to do, case by case

| What is lost | What you need | What to do |
| --- | --- | --- |
| The central's database | Master key and one destination | Install a new central, then **Restore an existing installation** |
| The central's machine | Master key and one destination | The same, on a new machine |
| A node | Another node with an agent | Restore the stack on the other node (mode **Full stack on another node**, see [Restore](restore.md)) |
| Portainer | A copy of its configuration | Backups and restores of the stacks go on. Put Portainer back from its copy ([below](#restore-portainers-configuration)) |
| The central and every catalog copy | Master key and destination access | The offline tool and plain restic (below) |
| The master key, central still running | The central | The key file is still on the central (`master.key` in the `data` volume): copy it again to a safe place. The interface never shows it a second time |
| The master key and the central | Nothing | The backups cannot be read any more |

## Rebuild the central: "Restore an existing installation"

**Make sure the old central is off for good** before you start. A rebuilt central is a full copy
of the old one: if both run, both work on the same repositories.

1. Install a new central as described in the [installation guide](../install.md). It must be
   reachable at the **same address and agent port** the agents used before: the same DNS name
   (point the name at the new machine) or the same IP address. The address and the port come
   back with the catalog, and changing them is not supported in this version.
2. Make the destination available to the new central. An NFS share needs nothing: the form asks
   for its server and shared folder. For a local destination, bind the folder into the central's
   container as in the installation guide. For an SMB, SFTP, FTP or S3 destination, mount it on the central's host
   with a tool of your choice and bind the mount point in the same way.
3. Open the web interface. Enter the setup code printed in the central's log, then choose
   **Restore an existing installation** instead of continuing.
4. Type the **Master key** (spaces, dashes and lower case do not matter), the **Folder** (the
   absolute path inside the container) and the **Ferryway folder** (`ferryway` unless you changed
   it). Click **Find the newest catalog**. Ferryway shows the date of the newest catalog
   version, the Ferryway version that wrote it and how many users, nodes and stacks it holds.
   - "No catalog copy was found there": check the folder and the Ferryway folder name.
   - "This master key does not open the catalog": the key is not the one of this installation.
   - "This catalog was written by a newer Ferryway": install that version (or a newer one) and
     restore again. A catalog from an older version is upgraded during the restore.
5. **Restore this catalog.** Ferryway rebuilds its database from the catalog in one step: if
   anything fails, nothing is changed and the wizard stays open. Then it writes the master key
   file, loads the certificate authority and leaves setup mode. Anything created earlier in this
   wizard (such as an administrator) is replaced.
6. **Sign in** with your usual username, password and two-factor code: users come back with the
   catalog.
7. **Agents.** The agents reconnect on their own: the certificate authority came back with the
   catalog, so their certificates are still valid. If they do not, check that the address and
   port the nodes use lead to the new central. Do not run the installation command again on the
   nodes: they are already enrolled.
8. **Differences.** At the end Ferryway compares the catalog with what the destinations hold and
   lists the differences: repositories that are missing, that do not open with the master key or
   that the catalog does not know, copies the catalog records but a repository does not have, and
   copies made after the catalog copy. The report stays available in **Data protection → Catalog copy**.

### After the rebuild: backups, schedules and cleanup stay suspended

The rebuilt central starts **suspended**. Until an administrator confirms that the old central
is off:

- no schedule runs: each run that comes due is recorded **Skipped** with the reason "suspended
  until an administrator confirms that the old central is off", and is not started later. The
  alert **Run skipped** opens and no heartbeat address is called (the old central may still
  call the same monitor);
- no backup starts, **Back up now** included. The safety copy of a restore is the one
  exception; if it finds a restic lock in the repository it fails instead of removing the lock;
- no old copy is forgotten or pruned, and no integrity check runs: the weekly maintenance pass
  waits, and a check, a prune or **Run maintenance now** asked by hand is refused. A check can
  remove restic locks that the old central or its nodes may still hold;
- no catalog copy is written;
- no move of copies to another destination starts, and a move that was open in the catalog
  ends **Failed** (reason: suspended after a recovery) without touching either destination;
- the periodic retry of copy metadata and the scan for unknown snapshots wait;
- the high-severity alert **Central suspended after a recovery** stays open, and every page
  shows administrators a notice with the button **The old central is off**.

Restores remain possible. Work that came with the catalog is not run, because the old central
asked for it and may still be running it:

- a backup queued in the catalog (by hand or of a schedule) is not sent: it ends **Skipped**;
- a restore open in the catalog ends **Failed** with no further step on the nodes. Its stack may
  be left stopped (also after a write the node had accepted, which then opens **Restore failed
  partway through the write**): the restore page offers **Start the stack as it is**, **Restore
  the safety copy** and **Retry**. Check the stack before using them;
- a stack found still running on the node a restore moved it from is reported by the alert,
  not stopped.

This keeps two centrals from stopping the same stacks at the same hour or deleting each
other's copies.

Switch the old central off for good first (stop its containers, or keep its machine off), then
click **The old central is off** and give a fresh code from your authenticator app. Schedules,
backups, clean-up, checks, the metadata retry, the scan for unknown snapshots and catalog
copies resume, and moves of copies can be started again; schedules that came due before the
confirmation stay skipped, and work closed when the catalog was restored is not resumed.

The restore is offered only while the new central is in setup mode. If the wizard already
created a new master key on this machine, Ferryway refuses to restore with a different one:
delete the new key file (`master.key` in the `data` volume) and restart the central first.

### Try it before you need it

Try the rebuild once after installing Ferryway, but **never point a test central at the real
destinations**. A restored central holds the real destinations with their credentials and, once
the old central is confirmed off, runs schedules and writes its own catalog copies (and removes old
versions) there. A wrong confirmation on a test central would harm the real installation. Instead, copy the
`catalog/` folder of one destination to a scratch folder on a spare machine that cannot reach the
real destinations (no NAS mount, no network route to the SFTP or S3 servers), restore from that
copy, check the result, then stop and delete the test central.

## Restore Portainer's configuration

Ferryway saves the configuration of every Portainer instance: users, access rules, environments,
stack files with their variables, and API keys. It does not save the containers or their data:
those are in the copies of the stacks. By default a copy is made every day at 04:00 in the
installation time zone; **Portainer** changes the days, the time and how many copies
are kept, and makes one at once (**Back up now**). A run missed while the central was off is made
at its next start, and a destination that failed is tried again after 15 minutes, then every
hour. A backup waits while a migration or a restore on another node uses that Portainer.

Portainer accepts a copy only when it is new and has no administrator yet, so you do the restore
yourself. **Restore…** on a copy shows these steps:

1. **Switch the old Portainer off for good.** Two instances with the same configuration would
   both control the same nodes, and both would update the stacks from Git.
2. Download the file and show its password. Each of the two asks for its own two-factor code.
3. Start a new Portainer on an **empty** data volume, with the same name and ports. Use the version
   of the copy, or a newer supported one.
4. On its first page choose **Restore Portainer from backup**. Give it the file, the password and
   the setup token, which is in the new container's log (`docker logs <container>`, line
   `setup_token=`). Portainer locks itself five minutes after its first start: if that happens,
   restart its container.
5. Portainer loads the copy by itself. Sign in with the old users.
6. Press **Test** on the instance in Ferryway. Its API key is in the copy, so the saved one works
   again.

**Stacks moved since the copy.** Portainer comes back with every stack where it was when the copy
was made. A stack that was moved to another node after that has its record on the **old** node:
starting or updating it there would run it twice, on old data. Each copy lists these stacks. After
the restore Ferryway raises the alert **Portainer has a stack on the node it left** for each of
them; remove that record in Portainer without starting it.

A copy marked **Not checked** has a format Ferryway does not know (for example the one of a FIPS
build of Portainer): it is kept, but Ferryway could not open it to look inside.

The copies of an instance removed from Ferryway stay on the destinations and can still be
downloaded. They are no longer thinned out.

## Without Ferryway: the offline tool and plain restic

Every repository is a standard restic repository. With the master key, the offline tool
`ferryway-recover` gives the restic password of a stack repository, of the catalog or of the
copies of a Portainer instance. It needs
neither the central nor the network, and it reads the master key only from standard input (a
file or a pipe), never from the command line. How to build it and all its options:
[`tools/recover/README.md`](../../tools/recover/README.md).

The examples use restic and a local folder as the destination. For another kind of destination
use the matching restic repository address (for example
`sftp:backup@nas.example.test:/srv/ferryway/...` or `s3:https://s3.example.test/bucket/...`; see
the restic documentation, "Preparing a new repository"). Run the commands as root (for example
in a `sudo -i` shell): restic restores file owners and permissions only when run as root, and
many services (databases in particular) refuse to start on files with the wrong owner. Keep the
password files private (`umask 077`) and delete them at the end. `master.key` below is a file that
holds the master key (the central's key file, or the key typed into a file).

### 1. Choose the repository and the copy

**With the catalog.** Get the catalog password, list the catalog versions and save the newest:

```sh
umask 077
ferryway-recover catalog-password < master.key > catalog.pass
restic -r /mnt/nas/ferryway/catalog --password-file catalog.pass snapshots --tag ferryway-catalog
restic -r /mnt/nas/ferryway/catalog --password-file catalog.pass \
  dump --tag ferryway-catalog latest /ferryway-catalog.json > catalog.json
```

`catalog.json` is the whole database as JSON. It holds password hashes and encrypted secrets:
keep it private and delete it afterwards. Each table is stored as a list of column names and a
list of rows. This [jq](https://jqlang.org/) command lists every copy the catalog knows, one per
line: stack, node, destination, repository id, time, kind, complete or not, data or definition
only, and the id of the data snapshot:

```sh
jq -r '
  def rows($t): .tables[] | select(.name == $t) | (.columns | map(.name)) as $c
    | .rows[] | [$c, .] | transpose | map({(.[0]): .[1]}) | add;
  (reduce rows("nodes") as $x ({}; .[$x.id] = $x.name)) as $nodes
  | (reduce rows("stacks") as $x ({}; .[$x.id] = $x)) as $stacks
  | (reduce rows("destinations") as $x ({}; .[$x.id] = $x.name)) as $dests
  | (reduce rows("repositories") as $x ({}; .[$x.id] = $x)) as $repos
  | rows("backup_copies")
  | select(.status == "ok" or .status == "meta_pending")
  | [$stacks[.stack_id].name, $nodes[$stacks[.stack_id].node_id],
     $dests[$repos[.repository_id].destination_id], .repository_id, .snapshot_time, .kind,
     (if .complete then "complete" else "incomplete" end),
     (if .definition_only then "definition-only" else "data" end), .data_snapshot_id]
  | @tsv' catalog.json | sort
```

Pick the line of your stack on the destination you are reading (a stack whose destination
changed can have copies on several destinations, each in its own repository). Prefer a
**complete** copy with **data** of kind `scheduled` or `manual`; `pre_restore` is a safety copy
made before a restore. Note its repository id and its data snapshot id. Do not use `latest`
instead: restic's newest snapshot in a repository can be a copy the catalog does not know (see
[Security](security.md)), a definition-only copy with no data, or a safety copy.

**Without the catalog.** List the repository folders: each name is a repository id.

```sh
ls /mnt/nas/ferryway/repos/
```

With the password of a repository (step 2), its copies and the manifest of each copy (which
names the stack and the node) can be read:

```sh
restic -r $REPO --password-file repo.pass snapshots --tag fw-kind=data
restic -r $REPO --password-file repo.pass snapshots --tag fw-kind=meta
restic -r $REPO --password-file repo.pass dump <meta snapshot id> /ferryway/manifest.json
```

Without the catalog nothing proves that a snapshot was made by Ferryway: a node writes its own
backups into the repository, so a node that was taken over could add a snapshot, with any tags
and any manifest. Do not use `latest`. Pick a data snapshot by its id, by its time (the times
of your schedules), and check what it holds (step 3) before you put it back.

### 2. Open the repository

```sh
REPO=/mnt/nas/ferryway/repos/0190f1a2-0000-7000-8000-00000000abcd
ferryway-recover repo-password --repository 0190f1a2-0000-7000-8000-00000000abcd \
  < master.key > repo.pass
restic -r $REPO --password-file repo.pass snapshots --tag fw-kind=data
```

Each backup is two restic snapshots: the data (tag `fw-kind=data`), with volumes under
`/data/volumes/<volume name>` and bind folders under `/data/binds/<host path>`, and the
metadata (tag `fw-kind=meta`), with the manifest and the definition under `/ferryway/`. Both
carry the tag `fw-op=<operation id>` of the backup that made them.

Without a tag filter you may also see a snapshot tagged `fw-kind=hot`: the first pass of a backup,
read while the stack was running. **Never restore it**: its files, databases above all, may not
agree with each other.

### 3. Restore one volume

`SNAP` is the data snapshot id chosen in step 1:

```sh
SNAP=4f3c2a1b
restic -r $REPO --password-file repo.pass ls $SNAP /data/volumes
restic -r $REPO --password-file repo.pass restore "$SNAP:/data/volumes/app_data" \
  --target /srv/restore/app_data
```

The files of the volume land directly in `/srv/restore/app_data`.

Put the files back into the Docker volume while the stack is stopped, then start it again:

```sh
docker run --rm -v app_data:/dst -v /srv/restore/app_data:/src:ro \
  alpine cp -a /src/. /dst/
```

`cp -a` keeps owners, permissions and file times, but not the times of symbolic links.

### 4. Get a copy of Portainer's configuration

The folder name under `portainer/` is the instance id. Two passwords are needed: the one of the
restic repository and the one of the file inside, which Portainer asks for.

```sh
ID=0190f1a2-0000-7000-8000-00000000cdef
ferryway-recover repo-password --repository $ID < master.key > portainer-repo.pass
ferryway-recover portainer-backup-password --instance $ID < master.key > portainer-file.pass
REPO=/mnt/nas/ferryway/portainer/$ID
restic -r $REPO --password-file portainer-repo.pass snapshots
restic -r $REPO --password-file portainer-repo.pass \
  dump <snapshot id> /portainer-backup.tar.gz.encrypted > portainer-backup.tar.gz.encrypted
```

The tag `fw-portainer=<version>` of a snapshot is the version Portainer had. Then go on from step 1
of [Restore Portainer's configuration](#restore-portainers-configuration).

Finally remove the password files and the restored copy:

```sh
rm -f catalog.pass repo.pass catalog.json
rm -f portainer-repo.pass portainer-file.pass portainer-backup.tar.gz.encrypted
rm -r /srv/restore
```

## Checks before you need them

- Keep the master key in two places, at least one of them offline.
- After the installation, run the "Without Ferryway" procedure once for one small volume.
- Try the rebuild of the central on a spare machine, from a copy of the `catalog/` folder.
