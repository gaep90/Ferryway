# Security model

What Ferryway protects, what it trusts, what an attacker can do from each foothold, what is never
logged, and what you must do on your side. To report a vulnerability, see
[SECURITY.md](../../SECURITY.md).

## The four boundaries

1. **Fixed operations on the agent.** The agent runs a closed list of typed operations
   (inventory, read a definition, back up, restore, create a volume or network, recreate a stack,
   stop or start a stack) and accepts them only from the central, over a connection the agent
   itself opens. There is no shell, no free Docker command and no free path. Access to the Docker
   socket is equivalent to root on the node, so this list, not the container, is what limits a
   central that has been taken over.
2. **Revocable certificates.** Every node has its own client certificate, issued by the
   central's private certificate authority after enrolment with a one-time token. Certificates
   last 90 days and renew automatically. Revocation closes the open connection at once and is
   checked on every connection and every data request.
3. **Copies nodes cannot delete.** Backup data goes through `rclone serve restic` in append-only
   mode on the central: nodes can add files but cannot delete or overwrite them. A permission
   checked on every request limits each node to the repository of an operation in progress
   assigned to it, read-only for a restore.
4. **Encryption.** Backups are encrypted by restic on the node, before they leave it. Secrets in
   the central's database (destination credentials, Portainer keys, two-factor secrets, channel
   secrets, heartbeat addresses, the certificate authority's key, stack definitions) are
   encrypted with AES-256-GCM under a key derived from the master key. The master key is shown
   once and must be kept outside Ferryway.

## Threat scenarios

| Scenario | What the attacker can do | What limits it |
| --- | --- | --- |
| **Compromised node** | Read that node's data and the copies of its own stacks; add fake copies to its own repositories during its own operations | Cannot delete or overwrite copies. Sees no other node's data and no destination credentials. Its certificate can be revoked, which closes the connection at once. Copies the central did not ask for show up as unknown copies, raise an alert, are never counted by retention and are deleted only by an administrator |
| **Compromised central** | Stop stacks, restore data, run any of the fixed operations on every node. Read the destination credentials and the master key, so read and delete every copy | No shell on the nodes: only fixed operations. Snapshots, versioning or object lock on the destination, which the central cannot undo. Two-factor sign-in and the audit log make a takeover harder and visible. Treat the central as your most sensitive server |
| **Stolen destination credentials** | Read or delete the encrypted files on that destination | The data is encrypted; without the master key it is unreadable. Destination-side snapshots or object lock against deletion |
| **Stolen web session** | What that user's role allows | Sessions expire after 30 minutes idle and 12 hours in total. Sensitive actions ask for a fresh two-factor code. The cookie is not readable by scripts and is `SameSite=Strict`. Every action is in the audit log |
| **Intercepted traffic between node and central** | Nothing readable | Mutual TLS on the agent port. The agent pins the certificate authority's fingerprint given in the install command and sends nothing before the check passes. Backup data is also encrypted by restic |
| **Intercepted enrolment token** | Enrol a fake node within 15 minutes, if used before the real one | Single use, 15-minute lifetime, only its hash stored, enrolment rate-limited. A new node shows in the list and has no access to existing repositories |

The fixed operations reduce the damage a compromised central can do; they do not remove it.

## What is never logged

Ferryway keeps secrets out of its logs, the audit log, alerts, notification messages and API
answers by design:

- passwords, two-factor secrets and codes, recovery codes, session tokens;
- the master key and the keys derived from it, repository passwords;
- destination credentials, Portainer API keys, channel tokens, header values and signing
  secrets, heartbeat addresses;
- enrolment tokens (only shown once, inside the install command);
- stack definitions and environment values: they are stored encrypted, shown only to
  administrators (with secret-looking values hidden), and in clear only on **Show in clear** or
  **Download**, which ask for a fresh code and are audited.

Ferryway runs no user hooks or scripts, so no user-written command can print a secret into its
logs.

The one exception by design is the **setup code**, printed once in the central's log while no
administrator exists, to prove that the person running the setup wizard can read that log. It
stops working when setup is finished.

## Other protections

- Two-factor sign-in is mandatory for every account. Passwords are hashed with Argon2id
  (at least 12 characters); 5 failures in a row lock an account for 5 minutes; sign-in and code
  attempts are rate-limited per client and for the whole central.
- Every request that changes something must carry the header `X-Requested-With: ferryway`, which
  a cross-site form or script cannot add. Strict security headers and a restrictive content
  security policy are set on every page.
- Every operation has a unique id and a deadline; the agent runs each id at most once and
  refuses late ones. While the outcome of an operation is unknown, no replacement is sent and
  the stack's locks stay in place.
- The agent writes a journal on disk before it stops any container and reads it back at startup,
  so stopped containers are started again even after a crash or a reboot.
- The central and the agent run with read-only root filesystems, no added capabilities and
  `no-new-privileges`. The agent publishes no port.
- Old data is purged on a schedule: sessions, operations, closed alerts, the audit log after 365
  days.

## Your side

### Protect the destinations from the central

The central holds the destination credentials and can delete. Against a compromised central, the
defence must live on the destination itself, out of the central's reach:

- **NAS**: scheduled read-only snapshots of the backup share, with a retention the central
  cannot change.
- **S3-compatible storage**: versioning plus object lock, if your provider supports them. How
  object lock and versioning interact with restic's lock files and with Ferryway's pruning has
  not been tested yet: plan for extra storage.

### Protect the master key

- Save it outside Ferryway when it is shown during setup, in two places, one of them offline.
- On the central it sits in its own file (mode 0600). Anyone who can read that file can decrypt
  every copy: include that machine in your protection plan.
- Try the recovery procedure at least once ([Catalog copy and recovery](recovery.md)).

### Keep the central dedicated

- Run the central on its own VM or LXC container, not on one of the Docker nodes it protects.
- Expose port 8080 only through your own HTTPS reverse proxy and set `FERRYWAY_TRUSTED_PROXIES`
  to that proxy's address. Publish the agent port (8443) directly to the nodes' network, never
  behind a TLS-terminating proxy. Keep port 8081 internal.
- Limit who can log in to the central machine and who holds the administrator role; use the
  observer role for people who only need to watch.
- Keep the clocks of the central and of the nodes synchronised.
- Prefer encrypted transports for destinations: FTPS rather than plain FTP, `https://` rather
  than `http://` for S3.
- Telemetry is off until an administrator switches it on in **Settings → Telemetry**, which shows the
  exact message: version, number of nodes and stacks, kinds of destination, a random identifier.
- Update the central first; the agents follow by themselves.
