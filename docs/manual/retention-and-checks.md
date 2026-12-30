# Retention, integrity checks and restore test

Only the central removes copies. Nodes can add copies but never delete them.

## Retention rules

Each stack keeps its copies by five counts:

| Count | Keeps |
| --- | --- |
| **Last copies** | The N most recent copies |
| **Daily** | The newest copy of each of the N most recent days that have a copy |
| **Weekly** | The newest copy of each of the N most recent weeks that have a copy |
| **Monthly** | The newest copy of each of the N most recent months that have a copy |
| **Yearly** | The newest copy of each of the N most recent years that have a copy |

"7 daily" means the 7 most recent days **that have a copy**, not the last 7 calendar days: a
stack that was not backed up for a month still keeps 7 daily copies. Weeks, months and years
count the same way, in the installation time zone.

The **installation default** is 7 daily, 4 weekly and 6 monthly (last copies 0, yearly 0). Each
count goes from 0 to 1000, and at least one must be above 0.

**Always kept**, whatever the rules:

- the most recent copy and the last successful copy;
- pinned copies;
- copies made before a restore, for 14 days;
- copies in use by a restore that is running.

Only scheduled and manual copies are counted by the rules.

### Set the rules of a stack

Stack page, tab **Retention** (administrators change, everyone sees):

- choose **Use the installation default** or set the stack's own counts;
- the **Preview** shows how many copies stay and how many go at the next cleanup, and lists
  them;
- **Save rules**. If the new rules remove copies that the current rules keep, you must type the
  stack name to confirm: a removed copy cannot be brought back.
- **Apply now** runs the cleanup of this stack at once instead of after its next run.

The installation default is changed in **Data protection → Maintenance → Default retention**. Before
saving, Ferryway lists the stacks that use the default and how many copies each would lose.

### Copies and why they are kept

The **Retention** tab lists every copy with the reason it is kept (**last copies**, **daily**,
**weekly**, **monthly**, **yearly**, **most recent**, **last successful**, **last copy with
data**, **pinned**, **kept before a restore until**, **in use by a restore**) or **Removed at
the next cleanup**. **Last copy with data** marks the newest copy that holds data while the
newest successful copy is definition-only (see
[Stacks with nothing to copy](stacks.md#stacks-with-nothing-to-copy)).

- **Pin** (with an optional note, up to 200 characters, no passwords) keeps a copy until someone
  unpins it.
- **Delete** removes one copy at once (typed stack name and a fresh code). The most recent copy,
  the last successful copy, the last copy with data, pinned copies and copies in use by a
  restore cannot be deleted. The space is freed at the next prune. These rules apply on each
  destination that holds copies of the stack, also one whose copies were kept there by a
  destination change; all the copies kept on such an old destination, the most recent too, can
  be deleted together (see
  [Delete the copies kept on an old destination](destinations.md#delete-the-copies-kept-on-an-old-destination)).
- **Show removed copies** shows the copies removed in the last 180 days.

## When copies are removed

The removal (restic `forget`, by copy id) runs:

- after each run, for the stacks the run copied;
- in the weekly maintenance window, for every stack;
- at once with **Apply now**.

Removing a copy hides it from restic but does not free its space: that is the job of the prune.

## The maintenance window

Once a week the central runs a maintenance pass over every repository:

1. **Cleanup**: removes the copies the rules no longer keep.
2. **Prune**: frees the space of removed copies.
3. **Integrity check**: `restic check` reads the structure of the repository and a different
   eighth of its data each week, so all the data is read again every 8 weeks. The catalog
   repositories are checked too.

The default window is **Sunday at 05:00** in the installation time zone. Change it in **Data protection
→ Maintenance → Maintenance window**. The window waits for the runs in progress to finish, and
never runs maintenance on a repository while a backup or a restore uses it. **Run maintenance
now** starts a pass at once. **Maintenance passes** lists the passes with their trigger, state
and counts (done, deferred, skipped, failed).

The summary line of **Data protection → Maintenance** counts repositories to verify, repositories not
checked for 14 days, failed prunes and unknown copies.

## The maintenance panel on the Destinations page

**Maintenance of the repositories**, below the destinations, lists each repository (including the
catalog copy on each destination) with its status, last check (and which part of the data it
read), last prune, last cleanup and unknown copies. Actions (administrators):

- **Check now**, or **Check now — read all data** for a full read;
- **Prune now**.

Each starts as soon as the repository is free. On a central rebuilt from its catalog copy, all
of them are refused until an administrator confirms that the old central is off (see
[After the rebuild](recovery.md#after-the-rebuild-backups-schedules-and-cleanup-stay-suspended)).

### A repository "to verify"

When a check finds a problem, the repository becomes **To verify** and the critical alert
**Integrity check failed** opens. Backups go on. Then:

1. Run **Check now — read all data** to see the extent of the problem.
2. Repair the repository outside Ferryway with restic (`repair index`, `repair packs`,
   `repair snapshots`), as the troubleshooting chapter of the restic documentation explains.
   The [recovery page](recovery.md#without-ferryway-the-offline-tool-and-plain-restic) shows how
   to open a repository with plain restic.
3. Run **Check now** again. When it passes, the alert closes.

The weekly window does not prune a repository to verify: pruning a damaged repository can lose
more data. A prune by hand then asks you to type the stack name.

## The restore test

An integrity check reads the repository; the restore test proves that a copy comes back. Ferryway
picks the stack tested longest ago, restores its latest copy into temporary volumes, reads every
file again, compares files, sizes, folders and links with the list saved with the copy, and
removes the volumes. The stack is not stopped or touched. The test covers the data: it does not
start the application.

**Data protection → Restore test** (administrators change it):

- **Automatic test**: on or off;
- **Every how many days**: 30, from 7 to 365. The test starts within 24 hours after the
  maintenance window opens, when no scheduled run and no maintenance is running;
- **Where to run the test**: on the stack's node, or always on one node you choose. That node only
  needs an agent; it does not have to run any stack.

The test restores one volume or folder at a time, so the node needs free space for the largest
one, plus a tenth of the disk (at least 1 GiB) that stays free. While it runs, backups on that
node wait.

The **Backups** tab of a stack shows the **Last tested restore**, and **Test now** starts one by
hand. A running test can be cancelled from Activity.

A failed test opens the critical alert **Restore test failed**; the next one that passes closes
it. A test that could not run (node away or busy, agent restarted) is listed as **Not run**, with
no alert: it says nothing about the copy. The automatic test tries again while its 24 hours last.

Not tested: copies of the definition only, and network volumes (NFS, CIFS), which a copy records
but does not contain.

## Unknown copies

An **unknown copy** is a copy in a repository that the catalog does not know: for example one a
node added that does not belong to a backup the central asked for, or one written by hand with
restic.
Ferryway finds them after backups and during maintenance. They are **never counted by the
retention rules and never removed by Ferryway on its own**. Each one opens the alert **Unknown
copy in a repository**.

**Unknown copies** on the Destinations page lists them with their repository, time, host and tags
(host and tags come from the copy itself and may be false). Administrators can:

- **Acknowledge** it: it stays, and its alert closes;
- **Delete** it (typed stack name and a fresh code): it is removed from the repository and
  cannot be brought back.
