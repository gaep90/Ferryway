# Troubleshooting

Where to look first:

- the **Alerts** page: every problem Ferryway detects opens an alert with its reason;
- the **Activity** page: each operation's steps, log and **What happened**;
- the central's log: `docker compose ... logs app` on the central machine
  ([installation guide](../install.md#your-settings-without-editing-the-repository));
- the agent's log: `docker logs ferryway-agent` on the node.

Logs never contain passwords, keys, tokens, stack definitions or environment values, so you can
share them when asking for help. Check them for host names you would rather not share.

## Installation and sign-in

| Symptom | Likely cause and what to do |
| --- | --- |
| Sign-in fails or returns to the sign-in page over `http://` | The session cookie needs HTTPS: go through your reverse proxy |
| "Setup code not accepted" | A restart printed a new code: copy the latest one from the log |
| Every user shows the proxy's address in the audit log | `FERRYWAY_TRUSTED_PROXIES` does not match the proxy: look for the warning in the central's log |
| The account is locked | 5 failed attempts in a row lock it for 5 minutes: wait |
| Lost authenticator | Sign in with a recovery code, or ask another administrator to **Reset two-factor** |
| `caddy` does not start | `app` is not healthy yet: read its log |

## Nodes

| Symptom | Likely cause and what to do |
| --- | --- |
| The enrolment command expired | 15 minutes passed: create a new command |
| The token was refused although the command was fresh | Tokens work once. If the first attempt reached the central but its answer was lost, revoke and delete the node, then add it again |
| The agent cannot connect | Check the address and port entered in the setup wizard, the host side of the 8443 mapping, the firewall, and that no TLS-terminating proxy sits in front of 8443 |
| **Unreachable** | The agent container is stopped, or the node cannot reach the central's agent port |
| **Docker not answering** | Docker is down on the node, or the agent cannot reach its socket |
| **Docker too old** | Update Docker Engine to 28 or later |
| **Clock out of sync** | Synchronise the node's clock (NTP) |
| **Inventory out of date** | Check that the agent is connected and up to date; use **Read inventory now** on the Stacks page |
| A stack is **Missing** | The last inventory did not find it on its node. If it was removed on purpose, **Remove from list** |

## Destinations

| Symptom | Likely cause and what to do |
| --- | --- |
| A local destination fails its test | The folder is not bound into the `app` container, or user `10001` cannot write it |
| SFTP test fails at **Server host key** | Confirm the host key; if the server's key changed on purpose, **Forget this key and test again** |
| FTPS test fails while writing | Some FTP servers lose large uploads over TLS 1.3: try **TLS 1.2 only** |
| "The server or its encryption changed: enter the password or keys again" | Stored secrets are only sent to the server they were entered for: type them again |
| A destination cannot be deleted | It still holds copies (also ones to be forgotten, missing ones or unknown snapshots), stacks use it, or work uses it (a move, a backup, a restore, maintenance). **Disable** it instead, or try again when the work has finished. Copies kept there by a destination change are never all removed by retention: delete them with **Delete these copies** in the stack's **Destination** section (see [Destinations](destinations.md#delete-the-copies-kept-on-an-old-destination)). If it will not come back, disable it, then use **Remove from catalog** |
| **Remove from catalog** is not shown, or is refused with "Only a disabled destination can be removed from the catalog" | The destination is still enabled. Also one whose connection fails must be disabled by hand first: **Disable** it, then **Remove from catalog** (see [Destinations](destinations.md#remove-an-unreachable-destination-from-the-catalog)) |
| Repository **Missing** | The destination folder is not mounted, or points elsewhere. Ferryway does not create a missing repository again by itself |
| Repository **Password does not match** | The folder holds another installation's repository |

## Backups

The reason of a failed backup is on its operation page under **What happened**. The most common:

| Reason | What to do |
| --- | --- |
| No destination | Choose a destination for the stack (tab **Settings**) |
| Destination unreachable, disabled or almost full | Nothing was stopped. Check the destination; free some space (at least 1 GiB) |
| Repository busy | Maintenance was running on the repository; nothing was stopped. Try again later |
| A bind folder or volume is a system folder or holds Docker's data | Exclude it on the **Components** tab |
| The stop would be longer than the limit | Nothing was stopped. Open the stack, tab **Backups**, and confirm the time shown |
| Downtime limit reached | The copy stopped and the stack was started again. Raise the stack's limit (tab **Settings**); the first copy takes longest, because every file is read again while the stack is stopped |
| The first pass failed | The part of the backup that runs with the stack up failed; nothing was stopped. The operation's log has restic's message |
| The stack did not become healthy after the restart | The copy is valid; check the stack now |
| Outcome unknown | The node stopped reporting. Wait for it to reconnect; if you know the operation ended, **Close as failed** |
| The node is busy | One long operation runs per node: the backup waits its turn |
| Incomplete copy | Some files could not be read; the operation page lists them. Check their permissions |

## Schedules

| Symptom | Likely cause and what to do |
| --- | --- |
| A run is **Skipped**, reason "central off" | The central was off at the set time. Schedules are never started late: use **Run now** if needed |
| A stack is skipped as busy | It is in two schedules at the same time, or its previous backup was still running |
| A stack is skipped, node unreachable | The node was not connected at its turn |
| The success heartbeat is not called | A stack failed, was skipped or has an incomplete copy; the run page shows each stack |
| Heartbeat **Failed** | The monitor's address did not answer with 2xx; the run page shows the error |

## Retention and maintenance

| Symptom | Likely cause and what to do |
| --- | --- |
| A copy is not removed | It is the most recent or last successful copy, pinned, in use by a restore, kept before a restore, or its metadata is still pending. The **Retention** tab says why |
| Space is not freed | Removing copies does not free space; the prune does, in the weekly window or with **Prune now** |
| Repository **To verify** | See [A repository "to verify"](retention-and-checks.md#a-repository-to-verify) |
| **Unknown copy** alert | See [Unknown copies](retention-and-checks.md#unknown-copies) |

## Restore

| Symptom | Likely cause and what to do |
| --- | --- |
| A check **Blocks the start** | The check says why: fix it and **Check again** |
| "These results are older than 30 minutes" | **Check again** before starting |
| Images not available on the node | Load them on the node by hand (images built locally are not copied), then **Check again** |
| "The definition asks for host-level access" | Download the definition and recreate the stack by hand |
| Waiting for Portainer | Portainer does not answer; Ferryway retries for 24 hours. **Try now**, or **Recreate with Ferryway instead** |
| "A Portainer stack named ... already exists" | A stack with that name exists in Portainer on the target environment, for example from an earlier failed attempt: remove it in Portainer, then check again |
| "Git updates are still paused" | Portainer does not answer or refuses the request: bring it back, then **Try now**. See [Git updates pause during the switch](migration.md#git-updates-pause-during-the-switch) |
| The stack is down on both nodes | The stop on the new node could not be confirmed. Check both nodes, then **Start the stack as it is** |

## Alerts and channels

| Symptom | Likely cause and what to do |
| --- | --- |
| A message is **Not delivered** | The channel shows its last failure: timeout, unreachable, certificate not trusted, redirect, refused by Telegram or by the mail server, or an HTTP status |
| The mail server does not offer STARTTLS | Choose **TLS** with port 465, or the port your provider gives for STARTTLS (usually 587) |
| Telegram refuses messages | Check the bot token and the chat ID |
| Links missing in messages | Set **Web address of Ferryway** in the channels tab |

## Catalog copy

| Symptom | Likely cause and what to do |
| --- | --- |
| "The catalog copy is missing" | A destination that had a catalog copy no longer shows it: fix the mount. Use **Create a new catalog copy here** only if it was emptied on purpose |
| "Does not open with this installation's master key" | The destination holds another installation's catalog |
| Locked | Another restic process holds a lock; Ferryway tries again in 15 minutes |
