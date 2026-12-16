# User manual

How to use Ferryway once the central is installed. To install the central and connect the
first nodes, see the [installation guide](../install.md).

Ferryway is pre-release software: read [Security model](security.md) and
[Catalog copy and recovery](recovery.md) before you rely on it.

## Pages

1. [Concepts](concepts.md): the words used in Ferryway and how the pieces fit together; the
   web interface.
2. [Nodes](nodes.md): the Nodes page, node states and warnings.
3. [Destinations and repositories](destinations.md): where backups are stored, how to add each
   kind, repositories, changing a stack's destination.
4. [Stacks and inventory](stacks.md): Compose projects, Portainer stacks and standalone
   containers; volumes, bind folders, exclusions and system folders; definitions.
5. [Backups and rounds](backups-and-rounds.md): backing up by hand, backup rounds and their
   schedules, heartbeat addresses, the Activity page.
6. [Retention and integrity checks](retention-and-checks.md): which copies are kept, the
   weekly maintenance window, pruning, integrity checks, unknown copies.
7. [Restore](restore.md): the three restore modes, the safety copy, Portainer stacks.
   - [Migration](migration.md): moving a whole stack to another node (phase 2; on the
     integration branch, not yet released).
8. [Alerts and notification channels](alerts.md): alerts, severities, Telegram and webhooks,
   the health endpoint.
9. [Users and access](users-and-access.md): roles, two-factor sign-in, confirmation codes,
   typed names, the audit log.
10. [Catalog copy and recovery](recovery.md): rebuilding a lost central, the offline recovery
    tool and plain restic.
11. [Troubleshooting](troubleshooting.md).
12. [Security model](security.md): what Ferryway protects, what it trusts and what it never
    logs.

All names and addresses in this manual are invented examples (`node-example`, `example.test`,
`192.0.2.x`).
