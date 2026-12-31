# Backups and schedules

## What a backup does

For each backup of a stack, the central and the agent go through these steps, shown on the
operation's page:

1. **Preparation.** The central checks the stack, the node and the destination. If the
   destination cannot be reached, is disabled or has less than 1 GiB free, or if the repository
   is missing or does not open with its password, the backup fails here and **the stack is not
   stopped**.
2. **First pass, stack running.** A short-lived service container on the node runs restic on the
   included volumes and bind folders, mounted read-only. It reads every file, compares the
   content with what the repository already holds and sends the new parts, encrypted on the
   node. This is where most of the time goes, and the stack keeps working. If it fails, the
   stack is not stopped. This pass is never a copy: it is not listed, cannot be restored and is
   removed by the next clean-up.
3. **Stop.** The agent writes its journal on disk, then stops the stack's containers in reverse
   dependency order. A stack with nothing to copy is not stopped (see
   [Stacks with nothing to copy](stacks.md#stacks-with-nothing-to-copy)).
4. **Copy.** restic runs again, with the stack stopped. This is the copy. It reads again the
   files touched since the last copy and sends only what the first pass did not (see
   [What is read again while the stack is stopped](#what-is-read-again-while-the-stack-is-stopped)).
5. **Restart.** The agent starts again the containers that were running before, **in every
   case**: success, error, timeout, cancellation, lost connection, agent or node restart.
6. **Health check.** The agent waits until the containers are running and, for those with a
   health check, healthy, up to the stack's **Health wait** (default 5 minutes).
7. **Metadata.** The central adds the stack's definition and a manifest (what was copied) to the
   same repository, linked to the copy. If that write fails, the data is safe and the metadata is
   tried again every 10 minutes (**Metadata pending**).

Backups always stop a stack that has data to copy, databases included: what you restore was
always copied with the stack stopped.

### What is read again while the stack is stopped

Normally only the files touched since the last copy: restic looks at the modification and change
times, the size and the inode, then reads each touched file in full and compares its content. A
large file that changes all the time, such as a database in one file, is read in full at every
copy, so the stack stays stopped for as long as that takes.

Every file is read again when:

- it is the first copy of the stack on that destination;
- the first pass finds a file whose content changed without any of those signs, or cannot make
  that comparison;
- **Read everything again while stopped** is on for the stack (stack page, tab **Settings**, off
  by default).

The operation's page says when this happened and why. With the option off, one case remains: a
file that changes without a sign between the first pass and the stop is copied with its previous
content; the next copy finds it. Turn the option on for a stack where that is not acceptable; it
stays stopped longer, in proportion to its data.

The first pass reads all the data at every backup: expect more disk and processor use on the node
while it runs.

### The downtime limit

Each stack has a **Downtime limit** (default 30 minutes, stack page, tab **Settings**). It runs
from the first stop until the copy ends; the first pass, with the stack running, does not count (it
has its own limit of 24 hours). When it is reached, the copy is stopped, the stack is started again
and no copy is kept.

When everything has to be read again after the stop, the node measures first, with the stack
running: how much data there is, and how fast it reads it from its disk. If the stop would last
longer than the limit, **the stack is not stopped** and there is no copy: the **Backups** tab of the
stack asks for your confirmation, with the time to expect. Confirming raises the limit of that stack
only and starts the backup again. A backup of a schedule does the same, and its alert says that your
confirmation is needed. Sending is not part of the measure: the data leaves the node in the first
pass, before the stop.

### If the stack does not come back

If the stack is not healthy after the restart, the copy is still valid, and the critical alert
**Stack not running after an operation** opens. Check the stack at once.

### Complete and incomplete copies

A copy is **Complete** when every file was read. When some files could not be read (for example
because of their permissions), the copy is **Incomplete**: it is kept, the files are
listed on the operation's page (up to 100), and the alert **Incomplete copy** opens. An incomplete
copy counts as a failure for its run: see [Run results](#run-results).

## Back up by hand

On the stack page, tab **Backups**, **Back up now** (administrators). If the node is busy with
another long operation or is not connected, the backup waits in the queue and starts when the
node is free. The tab follows it until it ends. A stack without a destination asks for one first; the
only one there is comes already chosen, and a new one can be added from there. On a central rebuilt from its catalog copy,
backups by hand are refused until an administrator confirms that the old central is off (see
[After a recovery of the central](#after-a-recovery-of-the-central)).

The **Backups** tab also lists:

- **Copies**: date, kind (**Scheduled**, **Manual**, **Before a restore**), size, data added to
  the destination, downtime and state, grouped by destination when there is more than one. Each copy has a **Restore** link (administrators).
- **Downtime history**: how long the stack stayed stopped at each backup.
- **Schedules**: the schedules the stack belongs to, with its position and the next run.
- **Restores**: the restore in progress, the last restores and **Restore this stack**.

## One operation per node

A node runs one long operation (a backup or a restore) at a time. Other backups for that node
wait on the central. Different nodes work in parallel.

## The Activity page

**Activity** lists the operations running, waiting and finished on every node, with filters for
state and type. **Show** picks the backups of schedules or those started by hand. States: **Waiting**, **Sent**, **Running**, **Succeeded**, **Failed**,
**Cancelled**, **Skipped**, **Outcome unknown**.

An operation's page shows its steps, progress (what has been read from the volumes, not what has
reached the destination), the log with a level filter, the result (copy, size, data added,
real downtime, unreadable files) and, for a failure, **What happened** with what to do.

- **Cancel**: if the stack is stopped, the node stops the copy and starts the stack again. A copy
  that is not finished is not kept.
- **Outcome unknown**: the node stopped reporting during the operation. The stack may still be
  stopped or already running again. Ferryway starts no other backup of that stack until the node
  reports the real outcome, and opens the alert **Operation outcome unknown for over an hour**
  after an hour. When the node reconnects, the agent reports from its journal. If you know the
  operation ended (for example the node was reinstalled), **Close as failed** (typed stack name
  and a fresh code); a late report from the node is still recorded.

Operations are kept for 180 days.

## Backup schedules

A **schedule** backs up a whole node, or a list of stacks, at a set time; each time it does is a
**run**. Open **Schedules → New schedule**:

| Field | Meaning |
| --- | --- |
| **Name** | 1 to 100 characters, unique |
| **Time** | `HH:MM`, 24-hour, in the schedule's time zone |
| **Days** | Every day, Monday to Friday, or any set of days |
| **Time zone** | By default the installation time zone. Each schedule keeps the zone it was saved with |
| **What to back up** | **The whole node** or **Only some stacks** (see below) |
| **Where the copies go** | **Use the destination of each stack**, or **Use this one for all**: only for this schedule, the destination chosen on the page of a stack does not change. A whole node always names one |
| **Stacks, in order** | Up to 500 stacks. Stacks of the same node are backed up in this order, one at a time |
| **Heartbeat** | Optional addresses called at the end of the run (see below) |
| **Enabled** | A disabled schedule does not run at its time; it can still be run by hand |

With **The whole node**, stacks found on the node later join by themselves, and a notice says so: new
ones, those that were removed and are back, and those a migration or a restore brings there. One that
comes from a node with a schedule of its own leaves that schedule.
Untick the ones to leave out. Ferryway's own containers are never included. Two kinds of stack are
included only if you tick them, because others depend on them while they are stopped: Portainer, and
a stack that answers on ports 80 or 443 (a reverse proxy). One that appears later is not backed up
until you choose; an alert asks for it.

A copy made on the destination of a schedule is a copy like the others: it can be restored, and it
follows the retention rules of its stack.

The editor shows the **Next runs**, including how daylight saving changes are handled: when the
time does not exist on a day (clocks go forward), the editor says when the schedule runs instead;
when it occurs twice (clocks go back), the schedule runs once, at the first.

Before saving, the editor warns about what would go wrong at the next run: a stack also in
another schedule at the same time, a stack without a destination, a node not connected now, a stack
missing from its node, more nodes than can work at once.

### How a schedule runs

- Stacks of the same node go one after the other, in the order of the list. Different nodes work
  in parallel, at most two at a time (**Nodes working at the same time in a run**: 1 or 2,
  default 2).
- A backup of a run that cannot start because its node is busy is skipped after the
  **Longest wait for a busy node** (default 60 minutes), so a stack is never stopped hours after
  the set time.
- A stack is skipped (with the reason shown) when it is missing from its node, its node is
  unreachable or revoked, a restore of it is in progress, its previous backup is still queued or
  running, or the outcome of its previous backup is unknown.
- **If the central is off at the set time, the run is skipped**: it is not started late when
  the central comes back. The run is recorded **Skipped** with the reason, the alert **Run
  skipped** opens and the failure heartbeat address is called. A run is also skipped, and not
  started late, when the central was not working at that time (host suspended or overloaded).
- After the run, the central removes the copies that the stacks' retention rules no longer keep
  (see [Retention](retention-and-checks.md)) and then writes the catalog copy.
- At the end, an **End of run summary** notice lists the stacks that succeeded, failed and were
  skipped, with duration and downtime for each.

Both schedule settings are on the **Schedules** page, card **Schedule settings** (administrators):
**Nodes working at the same time in a run** (1 or 2, default 2) and **Longest wait for a busy
node** (5 to 720 minutes, default 60).

### Run results

| Status | Meaning |
| --- | --- |
| **Succeeded** | Every stack succeeded with a complete copy |
| **Partly failed** | Some stacks did not succeed |
| **Failed** | No stack succeeded |
| **Cancelled** | An administrator cancelled the run |
| **Skipped** | The run was not started (central off, central not working, suspended after a recovery of the central, or an internal error) |

A stack whose copy is incomplete does not count as succeeded: a run with an incomplete copy is
never **Succeeded** and does not call the success heartbeat address.

The schedule page shows the next runs and the **Run history**. Each run's page shows the nodes and
the stacks with their state, reason, duration and downtime. A stack whose copy is incomplete, or
whose backup recorded no copy, shows **Failed** with that reason. Each stack that did not
succeed (failed, skipped, cancelled or with an unknown outcome) has a **Back up now** button
(administrators).

- **Run now** starts the schedule at once.
- **Cancel run**: stacks not started yet are cancelled. Backups already sent to a node go on; each
  can be cancelled on the Activity page.
- **Delete** (typed schedule name): the schedule no longer runs. Its history stays. A run in progress
  goes on only with the backups already sent.

### Heartbeat addresses

At the end of a run Ferryway can call an address of an external monitor, for example a push
monitor of Uptime Kuma (`https://monitor.example.test/api/push/<token>`):

- **Address when every stack succeeded with a complete copy**: called only when every stack
  of the schedule succeeded with a complete copy. If the call does not arrive in time, the monitor
  raises its own alarm, which also covers a central that is down.
- **Address when a stack did not succeed** (optional): called when the run ends **Partly
  failed** or **Failed**, and for a **Skipped** run (for example because the central was off;
  when several runs were missed, once).

No address is called for a run an administrator cancelled, for a schedule deleted meanwhile, or
while the central is suspended after a recovery (see
[After a recovery of the central](#after-a-recovery-of-the-central)).

Each call is an HTTP `GET` with a 10-second timeout; redirects are not followed; any 2xx answer
counts as success. A failed call is tried again after 10, 30 and 90 seconds. The run page shows
the heartbeat result.

The addresses contain the monitor's token: they are stored encrypted, never shown again, never
logged and never returned by the API. To change one, use **Replace** or **Remove** in the
editor.

The central's own health can also be watched from outside: see
[the health endpoint](alerts.md#the-health-endpoint).

## After a recovery of the central

A central rebuilt from its catalog copy keeps schedules, backups (also by hand), the removal of old
copies, integrity checks, moves of copies, the metadata retry, the scan for unknown snapshots
and the catalog copies suspended until an administrator confirms that the old central is off,
so that two centrals never work on the same repositories. While suspended, each run that
comes due is recorded **Skipped** with that reason, it is not started later, and no heartbeat
address is called. Backups queued in the catalog end **Skipped**; restores and moves open in the
catalog end **Failed** with no further step. Restores you start remain possible. See
[After the rebuild](recovery.md#after-the-rebuild-backups-schedules-and-cleanup-stay-suspended).
