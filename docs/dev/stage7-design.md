# Stage 7 design – alerts, notification channels, health, heartbeat ping

Contract for stage 7. Behaviour source: specification sections "Notifiche e battito" (canali,
eventi, regole, battito e salute), "Pianificazione" (proposta: battito), "Interfaccia web"
(pagina Avvisi), "Sicurezza" (definitions never in notifications; a test searches alerts for
secrets; expiry of alert rows) and the owner decisions: alerts in the web app plus Telegram and a
generic webhook in phase 1; WhatsApp only through an external gateway reached with the generic
webhook, never written in the code; email and Apprise are phase 3; definitions, variables,
passwords and log lines never appear in a message.

## Scope

In:
- Alert model: event, severity, message key and parameters, open/closed, per-user read flag,
  deliveries per channel.
- The 16 events of the specification with their severities; dedupe (one alert while a problem
  lasts, then one "resolved" message).
- Channels: web app (always on, no configuration), Telegram (bot token, chat id), generic webhook
  (URL, method, headers, body template with placeholders, optional HMAC signature). Parameters
  sealed in the database. Per channel: selected events, minimum severity, language, "send a test".
- Delivery worker: 1 attempt plus 3 retries with growing waits, then `failed`, shown in the web app.
- Health endpoint for external monitors.
- A reusable heartbeat ping sender (success URL, optional failure URL) for the scheduling stage.
- Hooks wired now: node unreachable for 10 minutes, certificate not renewed, repeated failed
  sign-ins, operation with an unknown outcome for more than one hour.
- Web: Alerts page (open, closed, mark read, close), channel settings, unread badge in the menu.

Out:
- Email and Apprise channels (phase 3, owner decision).
- Calling the hooks of later stages (backup failed, round skipped, integrity, restore test,
  unknown copy, incomplete copy, destination almost full, agent outdated, migration waiting,
  round summary): the hook functions exist in `ferryway_central.alerts` and are tested here; the
  stages that detect the conditions call them.
- Storing the round heartbeat URLs (scheduling stage owns the round model).
- Live updates over WebSocket: the pages poll.

## Events

`notify/events.py` is the single table. Two kinds:

- **lasting**: one open alert per `(event, key)` while the condition lasts. A repeat while open
  only counts (`occurrences`, `last_seen_at`) and sends nothing. When the condition ends the
  alert is closed and a "resolved" message goes to the channels that were sent the opening one.
- **one-shot**: created closed, never deduped, no "resolved" message.

| Event id | Specification row | Severity | Kind | Key | Closed when |
| --- | --- | --- | --- | --- | --- |
| `stack_not_restarted` | Uno stack non è ripartito dopo un'operazione | critical | lasting | `stack:<id>` | a later operation leaves the stack up (`alerts.stack_restarted`) |
| `stack_running_on_two_nodes` | – (not in the specification; fix of 22 Dec, stage 10 design point 31) | critical | lasting | `stack:<id>:node:<id>` (the node left) | a stop on that node succeeds, or its last inventory shows nothing of the stack running, or the claim is closed (checked every minute) |
| `integrity_check_failed` | Controllo di integrità fallito | critical | lasting | `repository:<id>` | the next check passes |
| `restore_test_failed` | Test di ripristino fallito | critical | lasting | `stack:<id>` | the next restore test passes |
| `backup_failed` | Backup fallito | high | lasting | `stack:<id>` | the next backup of the stack succeeds |
| `round_skipped` | Giro saltato | high | lasting | `rounds` | the next round starts on time; params list the skipped rounds (stage 6 resolved item 4) |
| `stack_skipped_node_unreachable` | Stack saltato perché il nodo non era raggiungibile | high | lasting | `node:<id>` | the node is reachable at the next round |
| `node_unreachable` | Nodo non raggiungibile da 10 minuti | high | lasting | `node:<id>` | the node is reachable again, revoked or deleted (reconciled every monitor tick) |
| `operation_unknown` | Operazione con esito sconosciuto da più di un'ora | high | lasting | `operation:<id>` | the operation has any other state (reconciled every minute) |
| `unknown_copy` | Copia sconosciuta trovata in un repository | high | lasting | `repository:<id>:snapshot:<id>` | an administrator closes it |
| `catalog_copy_failed` | – (not in the specification; added at integration) | high | lasting | `catalog:<destination id>`, or `catalog` when the export failed | the next catalog copy to that destination is written (`catalog`: the next round that reaches its targets) |
| `recovery_hold` | – (not in the specification; owner decision of 11 Dec, stage 11 design Resolved 22) | high | lasting | `recovery` | an administrator confirms that the old central is off (raised after a restore from the catalog and at every start while held) |
| `stack_running_on_left_node` | – (not in the specification; added at the stage 10 integration, its design point 31) | high | one-shot | `stack:<id>` | – (the restore stops the stack again and does not repeat the notice for an hour after a failed stop) |
| `restore_data_failed` | – (not in the specification; decision of 11 Dec: an in-place restore that fails partway through the write restarts the stack with an alert) | high | lasting | `stack:<id>` | a later in-place or full-stack restore of the stack succeeds |
| `copy_incomplete` | Copia incompleta | medium | lasting | `stack:<id>` | the next copy of the stack is complete |
| `destination_almost_full` | Destinazione quasi piena | medium | lasting | `destination:<id>` | free space is above the threshold again |
| `certificate_not_renewed` | Certificato di un agente non rinnovato | medium | lasting | `node:<id>` | the node has no late active certificate (reconciled every monitor tick) |
| `failed_logins` | Accessi falliti ripetuti | medium | lasting | `user:<id>` | the next complete sign-in of that user |
| `agent_outdated` | Agente da aggiornare | low | lasting | `node:<id>` | the agent reports a current version |
| `migration_waiting` | Migrazione in attesa di conferma da 7 giorni | low | lasting | `migration:<id>` | the migration is confirmed or rolled back |
| `round_summary` | Riepilogo di fine giro | info | one-shot | – | – |

Severity order: critical > high > medium > low > info.

An administrator can close any open lasting alert by hand (audited). If the condition is still
there, the next check opens a new alert, with a new message.

## Data model (`db/models_alerts.py`, migration `0007`, down revision `0006`)

- `alerts`: `event`, `severity`, `key`, `status` (`open`/`closed`), `params` (JSON, safe values
  only), `node_id`, `stack_id`, `operation_id` (nullable, `ON DELETE SET NULL`), `occurrences`,
  `last_seen_at`, `closed_at`, `closed_by` (`system` or a user id). Partial unique index on
  `(event, key)` where `status = 'open'`, on both dialects: the dedupe holds under concurrency.
- `alert_reads`: `(alert_id, user_id)` unique, `read_at`. No row means unread.
- `alert_channels`: `name` (unique), `kind` (`telegram`/`webhook`), `enabled`, `language`,
  `min_severity`, `events` (JSON list, or null for every event), `config` (sealed blob: the whole
  parameter set, AES-GCM with the db-secrets key, associated data
  `alert_channels:config:<id>`), `summary` (JSON, non-secret display values), `last_sent_at`,
  `last_error`, `last_error_at`, `updated_at`.
- `alert_deliveries`: `alert_id`, `channel_id` (both cascade), `kind` (`open`/`resolved`),
  `status` (`pending`/`sent`/`failed`/`cancelled`), `attempts`, `next_attempt_at` (indexed),
  `last_error` (fixed code), `sent_at`.

The models live in their own module, imported by `ferryway_central/db/__init__.py` so that
`Base.metadata` always holds them (migrations, parity test, application).

## Raising and closing (`notify/service.py`, facade `ferryway_central/alerts.py`)

- `raise_alert(db, event, key, params, node_id=, stack_id=, operation_id=)` runs in the caller's
  transaction and does no network I/O. Lasting event: insert inside a savepoint; on a unique
  conflict the open row is updated instead (`occurrences + 1`). New alert: one `pending`
  delivery per enabled channel that selects the event and whose minimum severity it reaches.
- `close_alert(db, event, key)`: closes the open alert; for every channel whose opening delivery
  was `sent`, a `resolved` delivery. An opening delivery still `pending` is `cancelled` and no
  "resolved" is sent: the user hears nothing about a problem that is already over. If that
  opening message was already on its way, the worker records it as `sent` and queues the
  "resolved" one (both sides lock the delivery row, so exactly one of them queues it). The
  worker locks the channel row first (`FOR NO KEY UPDATE`), in the same order as a channel
  update or deletion.
- The closing message says why the alert closed (`closed_by`): `system` the condition ended
  ("Resolved" and the event's resolved title); `gone` what the alert is about was removed or
  is no longer watched (a revoked or deleted node for `node_unreachable` and
  `certificate_not_renewed`, a destination that is no longer a catalog copy target): "No
  longer monitored" and the open title; a user id an administrator closed it by hand: "Closed
  by an administrator" and the open title (the problem may still be there; the node monitor
  opens a new alert on its next tick if it is). The delivery kind stays `resolved` in the
  data model; the web app shows it as "Closing" unless `closed_by` is `system`. The API
  returns `closed_by` as `system`, `gone` or `user`.
- List parameters that grow while an alert is open (`rounds` of `round_skipped`) are appended
  by `raise_alert(..., append=...)` under the alert's row lock, so parallel calls lose no
  entry (last 50 kept).
- Parameter values: strings (at most 200 characters), numbers, booleans, null, lists of strings.
  Keys that look like secrets are refused, as in the audit log. Hooks pass names, ids, times and
  counts only: never definitions, variables, passwords or log lines.
- `ferryway_central.alerts` keeps one async function per event (`node_unreachable(db, node,
  since)`, `backup_failed(db, stack, operation)`, ...) plus `resolve_*` counterparts. Later stages
  call these.

## Delivery worker (`notify/worker.py`, class `Notifier`)

- Started by the application lifespan. Every 5 s: due `pending` deliveries (oldest first, at most
  20) are sent; every minute: the unknown-operation check; every hour: the purge.
- Retries: 1 attempt plus 3 retries, waits 30 s, 2 min, 8 min (×4 each). Telegram's
  `retry_after` (HTTP 429) is honoured when longer, capped at 1 hour. After the fourth failure
  the delivery is `failed`; the alert and the channel show it in the web app.
- A channel that is disabled or deleted meanwhile: its pending deliveries are `cancelled`.
- A delivery whose message cannot be prepared (an unexpected error before the send) counts as a
  failed attempt with code `other`, so it ends `failed` instead of coming back forever.
- Sends run one at a time. A channel that times out or cannot be reached is not tried again in
  the same run: its other messages wait for the next run, and the due list is read again
  without that channel (up to 20 attempts per run), so a burst of messages for a dead channel
  does not hold up the others; a dead channel costs at most one timeout per run. Each request
  has an overall deadline of 12 s (`TIMEOUT` 10 s applies to each connect, read or write phase
  only; a receiver that answers one byte at a time is cut, code `timeout`). 12 s stays below
  the 15 s a loop gets to finish at shutdown. The HMAC timestamp is taken at the moment of each
  request.
- `retry_after` (Telegram body or `Retry-After` header, in seconds) counts only when it is a
  finite number above 0 and is capped at 1 hour (`nan`, `inf` or `1e20` are ignored, so the
  delivery still ends `failed` after its last attempt).
- At least once: a central that stops between the send and the database update sends that
  message again after the restart.
- Unknown operations: an operation in `unknown` whose `finished_at` (set by every path to
  `unknown`: disconnect, central restart) is older than 1 hour raises `operation_unknown`. Fast
  reads (`inventory`, `definition.read`) are excluded: they have no journal and go `unknown` on
  every disconnect.
- Purge: closed alerts older than `alerts.retention_days` (default 90) with their deliveries
  and reads; audited as `alerts.purge` when rows are deleted.

## Channels

Message (both channels): severity label (or how the alert closed, see "Raising and closing"),
the event title in the channel's language with its parameters, what happened (the failure
code of `backup_failed` and `catalog_copy_failed` explained from `activity.reasons` and
`alerts.catalogReasons`; an unknown code reads "Failure code: <code>"; not repeated in a
"resolved" message), then, when a public web address is set (setting `alerts.web_url`, for
example `https://ferryway.example.test`), the link to the operation (`/activity/<id>`, when
the alert has one) and the link to the alert. The alert page shows the same reason and links
to the operation page. A "resolved" message uses the event's resolved title.

### Telegram

- `POST <api_url>/bot<token>/sendMessage`, JSON `{chat_id, text}`, no `parse_mode` (plain text,
  so names need no escaping), `link_preview_options: {is_disabled: true}`. Text cut to 4096
  characters. Source: Telegram Bot API, core.telegram.org/bots/api ("Making requests",
  `sendMessage`: text 1-4096 characters; `ResponseParameters.retry_after`).
- `api_url` defaults to `https://api.telegram.org`; it can point to a self-hosted Local Bot API
  Server (same page, "Using a Local Bot API Server"). The tests use it to reach a local fake.
- Success: HTTP 200 and `ok: true`. Anything else is a failure with a fixed code.
- The token is part of the URL path: the URL is never logged, stored outside the sealed blob or
  put in an error.

### Generic webhook

- URL (`http` or `https`), method `POST`, `PUT`, `PATCH` or `GET` (no body), up to 20 headers,
  body format `json`, `form` or `text`, body template, optional HMAC secret.
- Placeholders `{{name}}`, fixed list: `event`, `severity`, `state` (`open`, `resolved`,
  `closed` for a closing message that is not a resolution, `test`),
  `title`, `message`, `node`, `stack`, `link`, `alert_id`, `time` (ISO 8601, UTC). Replaced by a
  regular expression, never by string formatting; an unknown placeholder is refused at save.
  In a `json` body each value is JSON-string escaped (the template puts the quotes); in `form`
  it is URL-encoded; in `text` it is inserted as is.
- Default template (json): `{"event": "{{event}}", "severity": "{{severity}}", "state":
  "{{state}}", "title": "{{title}}", "message": "{{message}}", "link": "{{link}}"}`.
  `Content-Type` defaults to the format's type unless a header sets it.
- HMAC: `X-Ferryway-Timestamp: <unix seconds>` and `X-Ferryway-Signature: sha256=<hex>` where the
  MAC is HMAC-SHA256(secret, `<timestamp>.<exact body bytes>`).
- Redirects are not followed (a 3xx is a failure), the response body is read up to 64 KiB and
  discarded, timeout 10 s per phase and 12 s overall. Success: any 2xx.
- WhatsApp: through the user's own gateway, configured as a webhook. No gateway is named in the code.

### Secrets in channel parameters

- The whole parameter set is one sealed blob. The API never returns the Telegram token, header
  values, the HMAC secret or the webhook URL path and query (only `scheme://host[:port]` as a
  hint). The body template and header names are shown: secrets belong in headers or the HMAC
  secret. A field left empty on update keeps the stored value, and an omitted field (webhook
  method, body format, headers, template; Telegram server) keeps the stored one. Stored secrets
  only go to the address they were entered for (owner decision of 11 Dec: a changed address
  needs the secrets again): when the webhook URL (scheme, host, port, path or query) or the
  Telegram server URL changes, the token, every header value and the signing secret must be
  entered again (or the secret removed), otherwise `secrets_required`. Compared after
  normalising: scheme and host lower case, default port, a trailing `/` of the path ignored.
- Error codes stored and shown are fixed (`timeout`, `unreachable`, `tls`, `http_<status>`,
  `telegram_refused`, `redirect`, `decrypt_failed`, `other`); exception text from the HTTP client is
  never stored or logged. The HTTP client's own request logger is silenced for these calls.
- Channel creation, change, deletion and test are audited with name and kind only.

## API (`api/alerts.py`, one router)

- `GET /alerts?state=open|closed&before=<id>&limit=` – every role; newest first; `unread` per user.
- `GET /alerts/summary` – `{unread, open, open_by_severity}` for the badge.
- `GET /alerts/{id}` – detail with deliveries (channel name, kind, status, attempts, error code).
- `POST /alerts/{id}/read`, `POST /alerts/read-all` – every role (the user's own read state).
- `POST /alerts/{id}/close` – admin; lasting alerts only; audited.
- `GET /alerts/events` – event ids, severities and kinds.
- `GET|POST /alerts/channels`, `PATCH|DELETE /alerts/channels/{id}`, `POST
  /alerts/channels/{id}/test` – admin only (observers do not see channel settings).
- `GET|PATCH /alerts/settings` – `web_url`, `retention_days`; read by every role, admin writes.
- `GET /api/v1/health` – no session, no CSRF header needed (GET). See below.

## Health endpoint

`GET /api/v1/health`: 200 `{"status": "ok"}` when the database answers, the instance lease is held
and the background workers run; 200 `{"status": "setup"}` before the setup wizard has finished;
otherwise 503 `{"status": "unavailable"}`. No names, counts or versions (it is unauthenticated).
`/healthz` (container health check) is unchanged.

## Heartbeat ping (`notify/ping.py`)

- `round_ping(success_url, failure_url, succeeded)`: on success calls the success URL; on failure
  calls the failure URL when set, otherwise nothing (the missing ping makes the external monitor
  raise its own alarm, specification). The scheduling stage calls it only after a round where
  every stack succeeded (owner decision of 10 Dec) or, for the failure URL, otherwise.
- `GET`, 10 s timeout per phase and 12 s overall, no redirects, success on 2xx. 1 attempt plus 3 retries after 10 s, 30 s,
  90 s. Returns a result with a fixed code.
- The URLs are treated as secrets (push monitors carry a token in them, for example Uptime Kuma's
  Push monitor `/api/push/<token>`): never logged or returned. `validate_ping_url` checks the
  scheme and length; the scheduling stage seals them in its own table.

## Web

- `api/alerts.ts` (types and calls), `stores/alerts.ts` (unread count, polled every 30 s with
  `background: true`, so an open tab does not keep the session alive).
- Sidebar entry "Alerts" (group System) with the unread count (text and number, not colour
  only); see "Integration (11 Dec)".
- `/alerts`: tabs Open, Closed, Channels (admins). Each alert: severity icon and label, title in
  the user's language from `alerts.events.<id>.title` and the parameters, times, occurrences,
  delivery problems, mark read, close (admins). `/alerts/:id` opens one alert.
- Channels: list, add/edit dialog (kind, name, language, minimum severity, events, kind fields),
  enable switch, send a test, delete (typed name). Settings card: public web address, retention.
- Every string under `alerts.*` in `en.ts` and `it.ts`. The webhook placeholder list is rendered
  from a code constant (vue-i18n would read braces as its own placeholders).

## Server-side message texts

Channel messages are written by the central in the channel's language. To keep Italian authored
only in the web catalog, the texts are the `alerts.events`, `alerts.severities` and
`alerts.message` keys of `web/src/i18n/locales/*.ts`, exported to
`central/src/ferryway_central/notify/catalog.json` by `./dev alerts-catalog` (generated and
committed, like the protocol code). A web test fails when the JSON differs from the catalogs; a
Python test checks that every event has both titles in every language with the same
placeholders. A new language needs no Python change.

## Resolved

1. Retries: 1 attempt plus 3 retries, waits 30 s, 2 min, 8 min; then `failed` (specification:
   3 retries with growing waits).
2. Read flag per user; observers can mark alerts read (it is their own state).
3. Closing by hand is admin-only. Observers see alerts but not channel settings.
4. Channel changes need the admin role, not a step-up code (not in the specification's step-up list).
   A change of destination needs the stored secrets again (see "Secrets in channel parameters").
5. Default for a new channel: every event, minimum severity `medium`, the installation language.
6. "Resolved" goes only to channels that were sent the opening message.
7. Repeated failed sign-ins: raised when a user is locked (5 failures), closed at that user's next
   complete sign-in. Failures for unknown user names lock nobody and raise nothing.
8. Unknown operation: `finished_at` is the moment the operation became `unknown`; fast reads excluded.
9. Webhook targets may be private addresses (a WhatsApp gateway is often on the LAN); only
   administrators configure them.
10. Webhook TLS: system CAs only in this stage.
11. Alert retention: closed alerts 90 days (setting). The specification says "read alerts 90
    days"; read marks are per user, so an alert counts as done once it is closed. Open alerts
    are never purged.
12. Health endpoint: unauthenticated, status only.
13. Ping sender: GET only; retries 10 s, 30 s, 90 s.
14. Delivery is at least once (a crash between send and commit repeats one message). Each
    delivery is claimed before the send (conditional update of `next_attempt_at`), so two runs
    never send the same message at the same time.
15. A channel without a language gets the installation language (setup wizard setting).
16. Deleting a channel drops its waiting messages and its delivery rows; the alerts stay.
17. Channel requests ignore proxy and `.netrc` settings from the environment (as the Portainer
    client does). A central that reaches the Internet only through an HTTP proxy cannot reach
    `api.telegram.org`; a self-hosted Bot API server or a webhook gateway on the LAN works.
18. The node monitor reads the open alerts in its read transaction and opens a write
    transaction only when an alert must be opened or closed.
19. Alert worker loop: sleeps first, then works (like the other background loops), so a short
    run of the central does no alert work.
20. Shutdown: the alert worker and the node monitor are not cancelled mid-run (a task cancelled
    inside a database session leaves its connection to the garbage collector). They wait with
    `loops.pause` and are ended with `loops.stop_task`: the current run (at most one send)
    finishes, a loop still busy after 15 s is cancelled. The worker stops between deliveries.
    The central's Compose file sets `stop_grace_period: 30s` (the Compose default is 10 s,
    Compose file reference, `stop_grace_period`), so the loops finish before SIGKILL.
21. Stored secrets are tied to the whole address (`secrets_required`): scheme, host, port,
    path and query of the webhook URL, the Telegram server URL (owner decision of 11 Dec). A
    path or query change on the same host is a new address: on a shared receiver
    (`https://hooks.example.test/tenant-a` to `/tenant-b`) the stored header values and the
    signing secret would otherwise reach another party. Telegram `api_url`: omitted keeps the
    stored server, `null` selects the public one (the web form always sends it).
22. The node monitor decides from the open alerts in the database, not from memory: a failed
    write is retried on the next tick, and after a manual close of an alert whose condition
    lasts, the next tick (15 s) opens a new alert with a new message.
23. Unknown copy: one alert per snapshot (key `repository:<id>:snapshot:<id>`): every unknown
    copy may be a forged one (specification, threat table), so each gets its own message.
    Closing it by hand acknowledges that snapshot: while a closed alert of the same key closed
    by an administrator is kept (alert retention, 90 days by default), later scans raise
    nothing for it, also after a restart (the in-process set of the backup service is only a
    cheap guard). After the purge, a snapshot still in the repository is reported again.
    Owner question.
24. `stack_not_restarted` carries the container name and the last state the calling stage reports;
    `round_summary` carries the counts, the round duration and the stacks grouped by outcome
    (`stacks_succeeded`, `stacks_failed`, `stacks_skipped`, each entry "name (duration s /
    downtime s)"; an empty group reads as a dash). `RoundStack` has an `outcome`: `succeeded`;
    `failed`, `incomplete` and `unknown` are listed as failed (an incomplete copy makes the
    round not successful, owner decision of 11 Dec); `skipped` and `cancelled` as skipped
    (specification: backup steps and end of round summary).
25. The manual close locks the alert row like the system close (`FOR UPDATE` on PostgreSQL).
26. Messages link to the alert and, when the alert has one, to its operation
    (`/activity/<id>`); the alert page links to the operation page.
27. Read marks are inserted with `ON CONFLICT DO NOTHING` on `(alert_id, user_id)`, so two tabs
    or a double click never fail on the unique index.
28. The badge store applies summaries in the order they were asked for: an older poll that
    answers late cannot bring back a stale count. The alerts list refreshes in the background
    the rows already shown (up to 200, older pages included), so "show older" pages are not
    dropped by the 30 s poll. Only the selected tab has `aria-controls`. On narrow screens the
    menu button shows a dot and "N unread alerts" in its name.

## Integration (11 Dec)

Stage 7 was built on an older base and replayed onto `main` after stages 5, 6, 10 (agent) and
11. Decisions taken there:

1. **Migration:** `s7_0001` became `0007` (down revision `0006`). `0008` adds the unique index
   `uq_backup_copies_repository_snapshot` on `backup_copies (repository_id, data_snapshot_id)`
   that stage 6 deferred (stage 6 item 30); the application check stays first. `0008` stops
   with a clear message when an old database already holds such a duplicate (nothing is
   changed); none can exist since the stage 6 check.
2. **Backup hooks (stage 6):** `backup/alerting.py` is now async and called after the
   backup's own commit; `notify/backup_hooks.py` (`AlertBackupHooks`, set as
   `Runtime.backup_alerts` by the application) opens one short write transaction per hook and
   logs only the error type if it fails (an alert never changes the backup). Resolving hooks
   were added: a succeeded backup closes `backup_failed`, a backup that stopped the stack and
   saw it healthy again closes `stack_not_restarted`, a complete copy closes
   `copy_incomplete`. A failure after a resolved one opens a new alert.
3. **Values a node can write** (container name and state, snapshot id, operation tag) are
   filtered by the adapter: failure codes `[a-z0-9_]{1,64}` (else `other`), container state
   `[a-z]{1,16}` (else none), name printable and at most 128 characters, snapshot id 64 hex
   characters (else `invalid-<16 hex of its SHA-256>`, so one odd snapshot keeps one alert
   and its text is never shown). The operation tag is never stored.
4. **Unknown outcome:** one source, the alert worker. Stage 6 backups keep `unknown_since`
   (no `finished_at` while unknown), fast reads `finished_at`; the worker uses
   `coalesce(unknown_since, finished_at)`. The stage 6 hook `operation_unknown` is a no-op in
   the adapter (the worker raises and closes the alert every minute).
5. **Unknown copy:** the orphan scan collects unknown snapshots and raises their alerts after
   the scan of each repository, outside its database session. The scan locks the operation
   (as the result handler does) and checks again for its copy before inserting one; an insert
   that still loses on the unique `(repository, snapshot)` index is skipped in a savepoint and
   the scan goes on. The result handler treats the same conflict as a reused snapshot id
   (warning `snapshot_reused`).
6. **Catalog copy (stage 11):** new lasting event `catalog_copy_failed`, severity high (owner
   question: the specification's table has no row for it). Raised and closed in the
   transaction that records the copy state. A round that lists its targets closes, as "no
   longer monitored", the alerts of destinations that are no longer targets (deleted, disabled,
   or of a kind that cannot hold the catalog); a round with no target at all closes them all. Closing an alert by hand (`alert.close`) and the
   purge (`alerts.purge`) no longer count as configuration changes for the catalog copy;
   channel changes still do.
7. **Destination and repository failures** (stage 5: rclone down for 10 minutes, repository
   missing, password mismatch) have no event of their own in the specification: they surface
   as `backup_failed` (reason `destination_unreachable`, `repository_missing`,
   `repository_password`) and `catalog_copy_failed`; the message and the alert page explain
   the reason code. Owner question.
8. **Restore (stage 10):** the central side is not built; no hook to wire. The stage 10
   central design calls `stack_not_restarted` and `stack_restarted` (its points on restore
   outcomes).
9. **Navigation:** the old top bar is gone (new sidebar). The Alerts entry sits in the System
   group (owner decision of 11 Dec). The unread count is polled by the application shell every
   30 s in the background (the drawer's navigation exists only while open). Expanded: a pill
   with the number (hidden from assistive technology) plus a visually hidden ", N unread" in
   the link's name; collapsed: a dot on the icon, the count in the link's name and in the hint.
   Theme tokens `danger` / `danger-foreground` (both themes, checked by the contrast test).
10. **Health endpoint:** "background workers run" covers every task the lifespan starts,
    those of the later stages included (backup sweep, rclone housekeeping, catalog copy):
    any of them ending gives 503. The unknown-outcome check takes its list of fast reads
    from `operations/store.FAST_TYPES`.
11. **Web palette:** the stage 7 components use the theme tokens (`muted-foreground`,
    `border`, `card`, `primary`, `danger`) instead of fixed colours.

## Tests

- Python (SQLite and PostgreSQL): dedupe and the partial unique index under concurrency, close and
  "resolved" deliveries, channel filters (events, severity, enabled), retries and `failed` with a
  controlled clock, Telegram and webhook against a local fake HTTP server (stdlib
  `ThreadingHTTPServer` on 127.0.0.1: body, headers, HMAC, JSON escaping, 429 `retry_after`,
  redirect refused), API roles, write-only secrets, audit, leak check (token, header value, HMAC
  secret, URL query never in responses, logs, audit or alerts), hooks (node unreachable,
  certificate, lockout, unknown operation), health endpoint, ping sender, catalog parity,
  model/migration parity, purge.
- Web (Vitest): alerts list and read, badge, channel form (write-only fields), catalog JSON in sync.
