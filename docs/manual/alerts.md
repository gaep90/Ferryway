# Alerts and notification channels

Ferryway raises an **alert** when something needs attention. The web interface always shows
every alert; **channels** also send messages outside Ferryway (Telegram, email, or any
service that accepts a webhook).

## Alerts

- A **lasting** problem gives one alert, which stays open while the problem lasts and closes by
  itself when it is resolved (a "resolved" message is sent). If the problem happens again while
  the alert is open, the alert counts the occurrences instead of opening a new one.
- A **notice** (one-shot) is created closed: for example the end-of-round summary.

The **Alerts** page has three tabs: **Open**, **Closed** and **Channels** (administrators). The
bell on the right of the top bar shows the number of unread alerts. Each alert shows when it opened, when it was last seen,
how often, a link to the operation when there is one, and the messages sent for it. You can
**Mark as read** one alert or **Mark all as read**; read marks are per user.

Administrators can **Close** a lasting alert. Closing does not fix the problem: if it is still
there, a new alert opens.

Closed alerts are kept for 90 days by default (**Keep closed alerts for (days)**, 7 to 3650, in
the channels tab).

## Events and severities

| Event | Severity | When |
| --- | --- | --- |
| **Stack not running after an operation** | Critical | A stack did not come back healthy after a backup, a restore or a step of a migration |
| **Stack may be running on two nodes** | Critical | A stack was started again on a node it had left and Ferryway could not stop it there (or does not know whether it did). Stop it by hand on that node; Ferryway tries again after an hour. Closes when the stack no longer runs there |
| **Integrity check failed** | Critical | A repository (of a stack, of the catalog copy or of the copies of Portainer's configuration) failed its integrity check |
| **Restore test failed** | Critical | A copy could not be restored, or what came out is not what it lists (the reason is in the message). Closes when the next test of the stack passes |
| **Backup failed** | High | A backup of a stack failed (the reason is in the message) |
| **Second copy missing** | High | A copy of a stack has been missing on its second destination for a day (the reason is in the message). Closes when every copy is there |
| **Round skipped** | High | A round did not run at its time (central off or not working, rounds suspended, internal error) |
| **Stacks skipped, node unreachable** | High | A round skipped stacks because their node was unreachable |
| **Node unreachable for 10 minutes** | High | A node has not been heard from for 10 minutes |
| **Operation outcome unknown for over an hour** | High | A node has not reported the outcome of an operation for an hour |
| **Unknown copy in a repository** | High | A copy the catalog does not know was found in a repository |
| **Catalog copy failed** | High | The catalog copy could not be written to a destination |
| **Portainer configuration backup failed** | High | The configuration of a Portainer instance could not be saved: Portainer did not give a good file, or a destination did not take it (one alert per destination). Closes with the next good copy, or when the backup of that instance is switched off |
| **Restore failed partway through the write** | High | An in-place restore failed after it had written data: a stack that was running runs again on partly restored data, one that was stopped stays stopped. Closes when a later full-stack restore of the stack succeeds, or a later in-place restore that writes again every volume and folder the failed one was writing |
| **Stack running on the node it left** | High (notice) | Containers that a restore left stopped on a node (the old node after a move, or the new node after a failed restore) were found running and are being stopped again |
| **Migration rolled back** | High (notice) | The switch of a migration failed and was undone: the stack runs on its old node again (see [Migration](migration.md#when-the-switch-fails)). |
| **Incomplete copy** | Medium | Some files of a stack could not be read during a backup |
| **Agent certificate not renewed** | Medium | A node's certificate is getting close to its end and was not renewed |
| **Repeated failed sign-ins** | Medium | A user was locked after repeated failed sign-ins |
| **Portainer has a stack on the node it left** | Medium | Portainer lists a stack on a node the stack was moved away from, usually because Portainer was restored from an older copy. Do not start or update it there: it would run twice. Closes when the record is removed. If you close it, it is not raised again for the same record |
| **Migration waiting for confirmation for 7 days** | Low | A stack was moved to another node over 7 days ago and nobody confirmed or went back. Closes when the migration ends |
| **End of round summary** | Information (notice) | A round finished: succeeded, failed and skipped stacks, with duration and downtime |

A central rebuilt from its catalog copy also keeps a high-severity alert open, "Central suspended
after a recovery", until an administrator confirms that the old central is off (see
[Catalog copy and recovery](recovery.md#after-the-rebuild-backups-rounds-and-cleanup-stay-suspended)).

The event list of a channel also shows events that this version does not raise yet (destination
almost full, agent needs an update, and events of features of later versions). You can select
them now; they start to arrive when a later version raises them.

## Channels

On **Alerts → Channels**, administrators add channels with **Add a channel**. Every channel has:

- a **Name** and **Send messages** (on or off);
- a **Message language** (English or Italian);
- a **Minimum severity**;
- **Events**: **Every event, also those added in later versions**, or **Only the events selected
  below**.

### Telegram

- **Bot token**, given by BotFather when you create the bot.
- **Chat ID**: the numeric ID of the chat, group or channel, or the public channel name.
- **Bot API server**: change it only if you run your own Bot API server.

### Email

- **Mail server (SMTP)** and **Port**.
- **Connection**: **STARTTLS** (usual port 587), **TLS** (465), or **Unencrypted, no sign-in** (25),
  only for a server on your own network. The server's certificate must be trusted by the central.
  Ferryway never sends a password on an unencrypted connection.
- **Sender**, one plain address.
- **User name** and **Password**: leave the user name empty if the server asks for no sign-in.
  Providers that only accept a browser sign-in need an app password, or a relay.
- **Recipients**: up to 20, one per line. They see each other's address.

A message counts as sent when the server accepts it for at least one recipient. **Send a test**
reports every refused recipient.

### Generic webhook

- **URL**: the address that receives the message. Put credentials in a header, not in the URL.
- **Method**: `POST`, `PUT`, `PATCH` or `GET` (a `GET` has no body).
- **Headers**: name and value pairs, for example an authorisation header.
- **Body format**: JSON, form fields or plain text, and a **Body template** with placeholders
  written `{{name}}`: `event`, `severity`, `state`, `title`, `message`, `node`, `stack`, `link`,
  `alert_id`, `time`. Values are escaped for the chosen format. The default JSON template is:

  ```json
  {"event": "{{event}}", "severity": "{{severity}}", "state": "{{state}}", "title": "{{title}}", "message": "{{message}}", "link": "{{link}}"}
  ```

- **HMAC signing secret** (optional): each request is then signed with HMAC-SHA256 over
  `<timestamp>.<body>`, sent in the header `X-Ferryway-Signature: sha256=<hex>` together with
  `X-Ferryway-Timestamp`. Check the signature on the receiving side.

For WhatsApp or other messengers, run a gateway of your own that accepts a webhook, and point a
generic webhook channel at it.

### Secrets of a channel

The bot token, the URL, header values, the signing secret and the mail password are stored encrypted and never shown
again: leave a field empty to keep the saved value. Editing a channel does not ask for a
confirmation code, but if you change its address (URL, Bot API server, or the server,
port, connection or user name of an email channel), you must enter the
secrets again: saved secrets are only sent to the address they were entered for. Deleting a
channel asks you to type its name; messages waiting for it are dropped.

### Delivery

**Send a test** sends a test message at once. Messages are sent in the background: any 2xx answer
from a webhook counts as delivered. A failed message is tried again after 30 seconds, 2 minutes and 8 minutes; a
`Retry-After` answer (or Telegram's equivalent) is honoured, up to one hour. Redirects are not
followed. A message that still fails is marked **Not delivered** on the alert, and the channel
shows its last failure.

**Web address of Ferryway** (channels tab, **Alert settings**): the public address of the web
interface, used for links in messages. Leave it empty to send messages without links.

Messages never contain passwords, keys, tokens, stack definitions or environment values.

## The health endpoint

`GET /api/v1/health` needs no sign-in and is meant for an external monitor. It answers:

- `200` with `{"status": "ok"}` when the database answers and the central's background work runs;
- `200` with `{"status": "setup"}` before the setup wizard is finished;
- `503` with `{"status": "unavailable"}` otherwise.

It reveals no names, counts or versions. Together with the round heartbeat (see
[Backups and rounds](backups-and-rounds.md#heartbeat-addresses)) it lets a monitor outside
Ferryway notice a central that is down.
