# Concepts

The words Ferryway uses, how the pieces fit together and how the web interface is organised.

## Words

| Word | Meaning |
| --- | --- |
| **Central** | The web application that runs everything: catalog, schedules, destinations, users. One per installation, on a machine of its own. |
| **Agent** | The small container on each Docker host. It runs only the fixed operations the central asks for. |
| **Node** | A Docker host with an agent. |
| **Stack** | A set of containers backed up and restored together: a Compose project, a Portainer stack or a single standalone container. In this manual "stack" means any of the three. |
| **Definition** | What is needed to recreate a stack: Compose files and `.env`, the Portainer stack, or the container description read from Docker. |
| **Destination** | Where backups are stored: a local folder or NFS mount, an SMB share, an SFTP or FTP server, an S3 bucket. |
| **Repository** | The encrypted restic archive of one stack on one destination. Each stack has its own; a stack whose destination changed and whose copies were kept on the old one has one on each. |
| **Copy** | One backup of a stack at a given moment: its data plus its definition. |
| **Schedule** | The rule: a whole node, or a list of stacks in order, backed up at a set time on set days. |
| **Run** | One time a schedule was carried out. |
| **Heartbeat** | A call to an address of your choice at the end of a run, so that a monitor outside Ferryway knows the backups ran. |
| **Master key** | The key created at the first installation, shown once, from which every other key is derived. |
| **Catalog** | The central's database: nodes, stacks, copies, users, settings. An encrypted copy of it is kept on every destination. |

## How the pieces fit together

- The **agent** on each node opens one connection to the central's agent port (8443) and keeps
  it open. The central sends operations over it: read the inventory, read a definition, back up,
  restore, stop or start a stack. The agent accepts nothing else, and never from anyone but the
  central.
- A **backup** stops the stack, then a short-lived service container on the node runs restic on
  the stack's volumes and bind folders. restic encrypts the data on the node and sends it through
  the central to the destination. The agent starts the stack again in every case and waits until
  it is healthy. Then the central adds the stack's definition and a manifest to the same
  repository, linked to that copy.
- **Only the central writes to destinations** and only the central knows their credentials.
  Nodes can add data to their own stacks' repositories during their own operations, but cannot
  delete or overwrite anything. Removing old copies (retention, pruning) is the central's job.
- A node runs **one long operation at a time** (a backup or a restore). Other work for that node
  waits its turn on the central.
- **Portainer** is optional. If you register a Portainer instance, Ferryway reads the definitions
  of Portainer stacks from it, can install agents through it and can recreate stacks through it
  during a restore. Backup data never goes through Portainer.

## The web interface

The bar at the top of every page has **Overview** and three groups, each opening a list of
its pages:

| Group | Pages |
| --- | --- |
| (top) | **Overview** |
| Work | **Stacks**, **Schedules**, **Activity**, **Restore**, **Migration**, **Alerts** |
| Infrastructure | **Nodes**, **Portainer**, **Destinations** |
| System | **Users and access**, **Data protection**, **Audit log** and **Telemetry** (administrators) |
| Your name | **Preferences**, **Security** |

- On a phone the same groups open in a menu that slides in from the left.
- The interface is in English and Italian. Each user picks a language in **Preferences**; it is
  stored with the account. Light and dark themes are available (stored in the browser).
- States are always shown with text and an icon, never by colour alone.
- Lists that change by themselves (Nodes, Stacks, Activity) refresh every few seconds while the
  page is open. If a refresh fails, a notice says the list may be out of date.
- **Overview** is the first page after sign-in, for every role. It refreshes every 30 seconds.
  At the top: how many stacks have a recent copy, which ones do not, and the next run. Below,
  its sections:
  - **Needs attention**, only when there is something: nodes that do not answer, unhealthy
    stacks, stacks without a recent copy, a last run that failed, succeeded in part or was
    skipped, open alerts by severity, repositories to look at. Each has a link to its page;
  - **Stacks**, as a table (type, health, last copy, last 14 days, next copy), as a calendar of
    the copies (press a day to see its backups) or as docks (the stacks piled on their node);
  - **Schedules**: the next ones and the outcome of the last one (a schedule missed while the central
    was off shows as skipped, with the reason);
  - **Space on the destinations**, as last measured, and **Repositories**: to verify, not checked
    for 14 days, last prune failed, unknown copies to review.
- Each user chooses the view, its options and the order of the sections: user menu, **Customise
  the Overview**. The choices are saved on the account and hold on every device.
- What the Overview calls a **recent copy**: a stack in an enabled schedule lacks one when its newest
  complete copy is not newer than one hour before the schedule's last planned run. While it
  runs, its previous run counts. After a schedule is enabled again or its time changes, and until it
  runs, the planned time before its newest one counts. A stack in no enabled schedule says "Not
  scheduled", in grey: it is not backed up automatically. Stacks the node no longer reports are left out. A
  copy's time is the node's, checked against the central's clock: when the node's clock is far
  off, the time the backup started on the central counts instead.
- In the calendar, a schedule that never started (the central was off) counts as skipped for the
  stacks that are in the schedule now and already were at that time.
- The bell on the right of the top bar shows the number of unread alerts and opens **Alerts**
  (on a phone, the number is on the **Alerts** entry of the menu).

## Roles in one line

Administrators can do everything. Observers see status, copies, activity and alerts, but cannot
change anything, start operations or see stack definitions. See
[Users and access](users-and-access.md).

## Limits of this version

- At most two destinations per stack: the main one and a
  [second one](destinations.md#a-second-destination).
- Locally built images are not copied: when a stack is recreated on another node, its images
  must be pullable there or loaded by hand.
