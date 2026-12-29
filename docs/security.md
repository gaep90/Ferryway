# Security model

What Ferryway protects, what it trusts, what an attacker can do from each foothold and what the
operator must do on their side. For the components and flows referred to here, see
[architecture.md](architecture.md). To report a vulnerability, see
[SECURITY.md](../SECURITY.md).

> **Status legend.** **Built**: implemented and tested in the first release. **Planned**:
> described in the specification for a later version, not implemented yet. Anything not marked
> otherwise is built. A backup tool is only as safe as its weakest built piece: check the marks
> before relying on a control. The same model, written for users, is in
> [the manual](manual/security.md).

## The four boundaries

Ferryway's security rests on four boundaries.

1. **Fixed operations on the agent**. The agent runs a closed list of
   typed operations and accepts them only from the central, over a channel the agent itself
   opens. No shell, no free Docker command, no free path, no image chosen by the central;
   names in parameters must exist in the node's inventory. The Docker socket is equivalent to
   root on the node (<https://docs.docker.com/engine/security/>), so this list, not the
   container, is what limits a central that has been taken over.
2. **Revocable certificates**. Every node has its own client certificate, issued
   by the central's private CA after enrolment with a one-time token. Node certificates last
   90 days and renew automatically; revocation closes the open channel at once and is checked
   on every connection and on every data request. Certificate verification cannot be
   turned off from the interface.
3. **Copies nodes cannot delete**. Data goes through `rclone serve restic
   --append-only` on the central. Nodes can add but cannot delete or overwrite (rclone
   documentation, confirmed on rclone 1.76.1 in stage 0 check C1, see
   [the stage 0 report](../spikes/stage0/REPORT.md)). A per-request permission limits each node to
   the repository of an operation in progress assigned to it, read-only for a restore; revoking
   a node refuses its next data request. Tested end to end with real restic, Caddy and rclone
   (`./dev py-test-data`): another node's repository, deleting a snapshot, `restic forget` and
   overwriting a file are refused.
4. **Encrypted secrets**. Backups are encrypted by restic
   before they leave the node. Secrets in the database are encrypted with AES-256-GCM under a key
   derived from the master key. The master key is shown once and must be kept outside Ferryway.

The copies of **Portainer's configuration** follow the same rules. The archive holds every
stack's variables, Git credentials and API keys, so Portainer encrypts it with a password before
it leaves Portainer (AES-256-GCM, the key from the password with Argon2id); Ferryway always sends
one, and refuses an archive that comes back in clear. The password is derived from the master key
and the instance id: it is never stored, logged or audited. The archive waits in the central's
data folder (`spool/`, readable by the central's user only) until it is written with restic, and is
then deleted. Nodes cannot reach these repositories: their data endpoint serves `repos/` only.
Downloading a copy and showing its password are for administrators, each with a fresh two-factor
code, and both are in the audit log.

## Threat scenarios

| Scenario | What the attacker can do | What limits it |
| --- | --- | --- |
| **Compromised node** | Read that node's data and the copies of its own stacks. Add fake copies to its own repositories | Cannot delete or overwrite copies (append-only). Sees no other node and no destination credentials. Reads and writes only during an operation of its own stack. Its certificate can be revoked, which closes the channel at once. Unknown copies raise an alert, are never counted by retention and are deleted only by an administrator |
| **Compromised central** | Stop stacks, restore data, run any of the fixed operations on every node. Read the destination credentials and the master key, so it can read and delete every copy | No shell on the nodes: only fixed operations. Snapshots, versioning or object lock on the destination, which the central cannot undo. 2FA and the audit log make the takeover harder and visible. This is the most sensitive system: see the recommendations below |
| **Stolen destination credentials** | Read or delete the encrypted files on that destination | Data is encrypted; without the master key the files are unreadable. Destination-side snapshots or object lock against deletion. A secondary destination (planned) |
| **Stolen web session** | Whatever the role of that user allows | Sessions expire after 30 minutes idle and 12 hours in total. Sensitive actions ask for a fresh 2FA code. Cookie not readable by scripts, `SameSite=Strict`. Every action is in the audit log (built) |
| **Intercepted traffic between node and central** | Nothing readable | Mutual TLS on the agent port. The agent pins the CA fingerprint given in the install command and sends nothing before the check passes. Backup data is also encrypted by restic |
| **Intercepted enrolment token** | Enrol a fake node within 15 minutes, if used before the real one | Single use, 15-minute lifetime, only its hash stored. Enrolment is rate-limited. A new node is visible in the node list and has no access to existing repositories |

The fixed operations reduce the damage a compromised central can do; they do not remove it.
Treat the central as the most important server on your network.

## Design principles

These requirements apply to every part of Ferryway. Each one exists because its absence causes
a known class of failure in backup tools: lost data, double execution, silent gaps or leaked
secrets.

| Principle | How Ferryway applies it | Status |
| --- | --- | --- |
| Run every operation at most once | Each operation has a unique id; the agent refuses ids it has already run. No replacement operation while an outcome is unknown | Built |
| Never release a lock early | Node and repository stay locked until the agent confirms the operation has ended, even across a lost connection | Built |
| The agent remembers | A journal on disk, written before any container is stopped and read back at startup, so stopped containers always restart | Built |
| Short-lived, revocable node credentials | 90-day node certificates, automatic renewal, immediate revocation that closes the live channel | Built |
| Logs survive reconnections | Log lines are numbered and resent until the central acknowledges them | Built |
| Secrets never reach logs by construction | No user hooks or scripts; only structured restic output and the agent's own messages are logged; definitions and environment values never appear in logs, alerts or API responses. An automated test suite (`central/tests/test_secrets_suite.py`) plants known secrets and searches logs, audit entries, alerts, notifications, API responses and the catalog copy for them; the end-to-end tests scan the alerts delivered to real channels. The only exception by design is the setup code, printed once in the central's log during first installation | Built |
| One versioned message schema | A single Protocol Buffers schema, with the protocol version negotiated when the channel opens; an agent with no common version is refused with a message to update it. Today there is one version; from the second one on, the central accepts the current and the previous version | Built |
| No silent gaps | A skipped scheduled run is recorded and alerted; an external monitor receives a heartbeat after each round (its URLs are stored sealed and never shown, logged or returned) | Built |
| Bounded storage | Operations, alerts, sessions and the audit log have expiry periods; expired rows are purged at startup and hourly | Built (sessions, audit, operations, closed alerts after 90 days; removed copies, maintenance operations and passes, restores and their operations after 180 days) |
| Least secrets on the wire | An operation carries only the password of the repository in use and a time-limited data permission; destination credentials never reach a node | Built |
| Continuous health checks | The agent checks Docker continuously and reports it in every heartbeat, not only at startup | Built |
| Re-check before acting | Schedule, stack and node are re-checked before every send; every operation has a deadline and is refused when late | Built |
| Close what you open | Live connections are closed at logout, at session expiry and at shutdown | Built: the web interface keeps no live connection (it polls); agent channels close at revocation and at shutdown |
| Secure defaults | Mandatory TOTP for every user, `Secure` cookies, strict security headers with a restrictive content security policy, CSRF header check, no CORS | Built |

Other requirements:

- Operation parameters accept only names present in the node's inventory.
- Images are minimal; signed images with a software bill of materials are planned before the
  first release.
- Dependencies are pinned and checked automatically for updates.
- Passwords are hashed with Argon2id (minimum 12 characters); 5 consecutive failures lock the
  account for 5 minutes; login and code attempts are rate-limited per client and per central
  (built).
- The audit log is append-only, exportable and never holds secrets (built).

## Operator recommendations

### Protect the destinations from the central

The central holds the destination credentials and can delete. Against a compromised central,
the defence must live on the destination itself, out of the central's reach:

- **NAS**: scheduled read-only snapshots of the backup share, with a retention the central
  cannot change.
- **S3-compatible storage**: versioning plus object lock. Object lock stores objects
  write-once-read-many and works only in buckets with versioning enabled; in compliance mode no
  user can delete a locked version before its retention date (source:
  <https://docs.aws.amazon.com/AmazonS3/latest/userguide/object-lock.html>; check your provider's
  own documentation for S3-compatible servers). How object lock and versioning interact with
  restic lock files and with Ferryway's pruning has not been tested yet; plan for extra storage
  until it is.
- **A secondary destination** (planned), ideally at another site and with different credentials.

### Protect the master key

- Save it outside Ferryway when it is shown during setup: a password manager or a printed copy
  kept somewhere safe. It is shown once only.
- Without the master key and without the central, the copies cannot be read by anyone, including
  you. With the master key and access to one destination, everything can be rebuilt
  ([recovery guide](manual/recovery.md)).
- On the central the key sits in its own file (mode 0600). Include that machine's protection in
  your plan: anyone who can read the file can decrypt every copy.
- A "verify the key" function and a reminder every six months are planned; try the recovery
  procedure ([recovery guide](manual/recovery.md)) at least once after installation.

### Keep the central dedicated

- Run the central on its own VM or LXC container, not on one of the Docker nodes it protects: if
  a node is lost, the central is what restores it.
- Expose port 8080 only through your own HTTPS reverse proxy and set `FERRYWAY_TRUSTED_PROXIES`
  to that proxy's address (for example `192.0.2.5`). Publish the agent port (8443) directly to the
  nodes' network; never put a TLS-terminating proxy in front of it. Keep port 8081 internal.
- Limit who can log in to the central machine and who holds the admin role; use the observer role
  for people who only need to watch.
- Keep the clocks of the central and of the nodes synchronised: certificates and TOTP codes
  depend on them.
- Update the central first; agents later than 0.2.0 follow by themselves. The central can only
  choose the tag or digest of an agent's image: the agent refuses another registry or name.
