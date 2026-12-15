# Stage 11 design – catalog copy and recovery

Contract for stage 11. Behaviour source: the specification, sections "Perdita del centrale e
recupero", "Percorso dei dati e cifratura" (keys), "Installazione e configurazione" (first
installation, "restore an existing installation") and "Centrale" (startup). Owner decisions used
here (1 Dec): Ferryway saves a copy of its own catalog together with the backups (nodes, stacks,
schedules, existing backups); a new Ferryway is rebuilt from the repository plus the key; the key
is kept outside Ferryway. Specification proposals followed: the catalog copy holds nodes, stacks,
rounds, destinations, copies, definitions, users, settings and the certificate authority; it
lives in a dedicated repository on every destination, encrypted with a key derived from the
master key; it is refreshed after every round and a few minutes after every configuration
change; the last 30 versions are kept; agents reconnect on their own when the central's address
is the same, because the CA comes back with the catalog; the central compares catalog and
repositories and reports the differences; an offline tool gives repository passwords.
Evidence: `spikes/stage5/REPORT.md` (D3 exit codes, catalog path), `spikes/stage6/REPORT.md`
(B4 copy layout), and the restic checks listed under "Verified" below.

In: catalog export (format, consistency, encryption, retention, triggers), catalog repository
location abstraction, "restore an existing installation" in the setup wizard (API and UI),
catalog-versus-repositories comparison (engine and probe; catalog-side providers plug in),
`tools/recover` commands and procedure, `docs/recovery.md`.
Out: wiring the round trigger to the scheduler (stage 8), destination kinds other than `local`
for the wizard form and for catalog targets (stage 5 registers them), the "copies" side of the
comparison (stage 6 registers it), alerts (stage 7 hook only), "verify the key" and its 6-month
reminder (later stage).

## Resolved

Technical points settled here (no owner decision needed).

1. **Format: portable JSON, not an SQL dump.** One UTF-8 JSON document,
   `ferryway-catalog.json`, independent of SQLite or PostgreSQL. Envelope: `format`
   (`ferryway-catalog`), `format_version` (integer, 1), `schema_revision` (Alembic revision of
   the exporting database), `ferryway_version`, `created_at`, `tables` (list, parent tables
   first). Each table: `name`, `columns` (`name`, `type`), `rows` (lists in column order).
   Column types: `uuid` (text), `datetime` (ISO 8601, UTC), `binary` (base64), `json`, `bool`,
   `int`, `str`. The importer decodes by these declared types, so it does not depend on the
   current models.
2. **Every table is exported, except a short deny list.** Tables come from the models at run
   time (`Base.metadata.sorted_tables`), so tables added by other stages are included without
   code changes. A table found in the database without a model stops the export (no silent
   gap). Not exported: `sessions`, `mfa_challenges`, `instance_lease` (restoring it would make
   the running central lose its own lease and stop), `login_states` (lockout counters),
   `enrollment_tokens` (15-minute one-time tokens). Settings under `setup.`, `catalog.` and
   `recovery.` are not exported (wizard state and this installation's copy state). The audit log
   is exported: it is history the specification wants kept, and it holds no secrets.
3. **Encrypted columns stay encrypted.** Values sealed with the db-secrets key (TOTP secrets,
   CA key, Portainer API keys, definitions, destination secrets) are copied as ciphertext with
   their row ids unchanged; the associated data is `table:column:row-id`, so they open again
   after a restore with the same master key. A test unseals the CA key and a TOTP secret after a
   restore made with the typed master key only.
4. **Consistent snapshot.** All rows are read in one transaction: on PostgreSQL with
   `REPEATABLE READ` (one snapshot for every statement), on SQLite with a deferred `BEGIN`
   (execution option `SQLITE_READ_ONLY` read by the engine's `begin` listener, a few lines in
   `db/engine.py`). In WAL mode a read transaction sees one snapshot and does not hold the write
   lock (https://www.sqlite.org/isolation.html, https://www.sqlite.org/wal.html#concurrency), so
   a large export never makes writers wait past the 5 s busy timeout; a two-connection test
   checks both. restic runs after the transaction has ended. On load, a missing value of a
   nullable JSON column becomes SQL NULL (`JSON(none_as_null=True)`, chosen per column from the
   schema) and JSON `null` in a NOT NULL column, so `IS NULL` filters behave as before; the
   export cannot tell SQL NULL from JSON `null`, and the ORM reads both as None.
5. **Encryption and password.** restic encrypts the repository. Its password is the catalog key
   (HKDF label `ferryway/v1/catalog`, stage 2) encoded as base64url without padding, the same
   encoding as repository passwords. Shared vectors gain `expected_password` for the catalog
   label; `tools/recover catalog-password` prints it.
6. **Repository location abstraction.** `RepositoryLocation` = restic `-r` value, extra restic
   options, extra environment (secrets) and a safe label. restic runs with a scrubbed environment
   (`PATH`, `HOME`, the location's variables, `RESTIC_PASSWORD`), `--no-cache`, and its stderr
   is reduced to a safe message before it reaches logs or responses (no environment value can
   appear: values are never passed as arguments). The catalog repository of a destination is
   `<root>/catalog` (stage 5 layout: the node-facing rclone serves only `<root>/repos`, D3).
   Built-in kind: `local` (`<path>/<root>/catalog`). Stage 5 registers the other kinds with
   `locations.register_destination_kind` (a location for `<root>/<folder>` and a folder
   listing) and the destinations of the running central with
   `locations.set_destinations_provider` (enabled destinations, secrets decrypted); the catalog
   targets are derived from them (one per destination).
7. **Snapshot identity.** `restic backup --stdin --stdin-filename ferryway-catalog.json`, fixed
   `--host ferryway-central`, tags `ferryway-catalog`, `fw-format=1`, `fw-schema=<revision>`.
   Readers list `snapshots --json --tag ferryway-catalog` and pick the newest by `time`
   themselves; they never rely on `latest` or on the host name, so a catalog written by a
   central with another name is found too.
8. **Retention: last 30, by explicit ids.** After a successful copy the central lists the catalog
   snapshots, keeps the 30 newest by time and runs `forget <ids>` then `prune` (the stage 5 rule:
   explicit ids, never a policy). The catalog repository is not reachable by nodes.
9. **Skip identical copies.** An HMAC-SHA256 (keyed with the catalog key, so the stored value
   says nothing about the content) of the canonical JSON without `created_at` is kept per
   target; an identical catalog is not written again. Successful copies write no audit entry (it
   would change the next catalog). Accepted limit: the audit log travels in the catalog, so any
   audited action (a sign-in, a copy request) makes the next catalog different; the skip mainly
   saves writes when nothing at all happened. A digest without the audit log would leave the
   newest audit entries off the destinations, which is worse.
   Failures are audited (`catalog.copy`, outcome `failure`, reason code) when a target starts
   failing or its reason changes, not at every 15-minute retry. Every failure is a result, never
   an exception: invalid destination parameters (`destination_invalid`, `kind_unsupported`) fail
   that target only; an export failure fails every target (`catalog_unknown_table`, the likeliest
   after a merge, or `catalog_export_failed` with a generic message, never SQL text); anything
   else (a broken destinations provider) gives one result without a key
   (`catalog_copy_failed`, audit target `catalog`, `last_error` in the state). A state that
   cannot be saved is logged. Per target the state keeps the last attempt (`at`, `ok`, `code`)
   and the last success (`last_success_at`, `snapshot_id`), and the location label.
10. **Triggers.** `CatalogCopier.notify_round_finished()` (copy now; called by the scheduler of
    stage 8), `notify_config_change()` (copy 5 minutes after the last change, at most 30 minutes
    after the first pending one), `copy_now()` (admin button and tests). Configuration changes
    are detected without touching other modules: every successful audit entry whose action does
    not start with `auth.`, `audit.`, `setup.`, `definition.`, `inventory.`, `maintenance.`,
    `catalog.` or `recovery.`, and is not a `*.test`, counts. A failed copy is retried after 15
    minutes. Two deadlines: the debounced change deadline (moves later with each change, up to
    the cap) and the round/retry deadline (only ever earlier); the copy runs at the earlier, so a
    configuration change never delays a round copy. State (last attempt, last success, per-target result and hash) is the setting
    `catalog.state` (not exported): no new table and no migration.
11. **Schema version on restore.** Alembic revision ids are not ordered across stages, so
    "newer" means "unknown to this installation's migration scripts" (exact match against
    `walk_revisions()`: no prefix, no symbol such as `head`): such a catalog is refused
    (`catalog_too_new`). A `format_version` above 1 is refused too. A known older revision is
    restored by building the empty schema at that revision, loading the rows, then upgrading to
    head.
12. **Restore is one transaction.** Fetch and validate the whole catalog first. Then write the
    master key file (refused with `master_key_exists` if a different key file is already there;
    kept if it is the same key; removed again if the next step fails). Then, in one
    database transaction: drop every table, create the schema at the catalog's revision, insert
    the lease row of the running central, load the rows, set `setup.completed`, upgrade to head,
    mark nodes disconnected. A failure rolls everything back (the wizard stays where it was).
    Then: load the keys, leave setup mode, drop the temporary setup key, audit
    `catalog.restore` in the restored database, write the agent-port certificate from the
    restored CA (this is what lets agents reconnect), mark operations left open as `unknown`,
    run the comparison. A failure after the rebuild does not fail the answer: the
    installation is restored (the setup code no longer works), so the answer is `ready` and
    the report says what could not be checked. Each later step (setup key removal, CA read,
    audit, agent-port certificate, open operations, comparison) is wrapped and logged on its
    own; a test makes the CA read and the audit write fail.
13. **Where the restore is allowed.** Only while setup is not completed, with the setup code,
    at any wizard step: a pending admin of the interrupted wizard is replaced by the catalog's
    users, who sign in with their own passwords and 2FA.
14. **Comparison.** A pure function compares what the catalog expects (repositories with
    their destination and snapshot ids, from registered providers) with what the probe finds
    (repository folders under `<root>/repos/`, whether each opens with its derived password,
    its snapshot ids). Kinds of difference: `repository_missing`, `repository_unreadable`,
    `repository_unknown`, `snapshot_missing`, `snapshot_unknown`, `destination_not_checked`.
    Anything that cannot be checked is reported as not checked, never as missing. Stage 5 and 6
    register the catalog side (`register_expected_provider`); until then the report lists the
    repositories found on the destination and says the catalog side is not checked. The
    report is stored in the setting `recovery.report` and readable by admins after sign-in
    (`GET /api/v1/recovery/report`); `POST /api/v1/recovery/compare` runs it again.
15. **Restore API** (setup code required, wizard lock held):
    `GET /api/v1/setup/restore/kinds` (no code: names of the destination kinds the wizard can
    open), `POST /api/v1/setup/restore/inspect` {master_key, destination} → newest catalog
    (snapshot id, date, Ferryway version, schema revision, row counts, compatible or the
    reason), `POST /api/v1/setup/restore/apply` {master_key, destination, snapshot_id} →
    `{mode: "ready", ca_fingerprint, report}`. `destination` = {kind, params, secrets, root}
    (the stage 5 form shape). Errors: `catalog_not_found` (restic exit 10, D3),
    `master_key_wrong` (exit 12, D3), `destination_unreachable`, `catalog_too_new`,
    `catalog_invalid`, `kind_unsupported`, `master_key_invalid`, `master_key_exists`,
    `snapshot_gone`. Admin API: `GET /api/v1/recovery/catalog` (copy state),
    `POST /api/v1/recovery/catalog/copy` (copy now), `GET /api/v1/recovery/report`,
    `POST /api/v1/recovery/compare`, `GET /api/v1/recovery/hold`,
    `POST /api/v1/recovery/hold/confirm` (Resolved 22).
16. **Offline tool.** `ferryway-recover repo-password --repository <uuid>` (stage 2) and
    `catalog-password` (new). No extraction command: plain `restic dump` gives the catalog JSON.
    `docs/recovery.md` (since moved to the user manual, `docs/manual/recovery.md`; the old
    file points there) documents the procedure with the catalog and without it (the folder names
    under `repos/` are the repository ids), down to one volume restored with plain restic and
    copied into a Docker volume; that procedure was run end to end with restic 0.20.0 and a local
    folder (10 Dec). The data snapshot layout (`/data/...`, stage 6 B4) and the manifest lookup
    are marked as planned until stage 6 is merged.
17. **Tests.** Real restic 0.20.0 (binary copied from the official image into `.cache` by the
    new `./dev py-test-restic`; tests that need it are skipped without `FERRYWAY_TEST_RESTIC`),
    SQLite and PostgreSQL (`./dev py-test-pg-restic`). `FW_TEST_NAME_PREFIX` names the throwaway
    containers and network of those two commands.
18. **Web.** The "Restore an existing installation" button of the setup-code step is enabled:
    it takes the typed setup code and opens the restore form (master key, kind, folder, Ferryway
    folder), then the catalog found, then the comparison report and "go to sign-in". Texts live
    under the `recovery` namespace; the old `setup.code.restoreHint` key is no longer used. The
    master key field is masked (`type=password`) with a show/hide toggle.
19. **No silent new catalog repository.** `restic init` runs only for a target never written
    at its current location (state `location` + `last_success_at`). A target that had a copy
    and now answers "repository not found" (exit 10) fails with `catalog_not_found`: an
    unmounted folder must not get a fresh repository on the central's own disk. An admin can
    ask for a new one on one destination (`POST /recovery/catalog/copy` with
    `{"recreate": "<destination key>"}`, recorded in the `catalog.copy_request` detail; the
    Settings panel offers it on that error only, with a warning); the other destinations keep
    the rule. The state's `location` is where the last successful copy is (a failure keeps it),
    so a destination moved by a stage 5 edit starts a new repository at its new place.
20. **Admin panel.** Settings → Catalog copy (admins only; observers get 403 on all four
    `/recovery` routes, tested): last copy and failure reason per destination, copy now,
    recreate, the stored comparison report and "compare again". The stage 7 alert remains a
    hook.
21. **CI.** `.github/workflows/ci.yml` runs `./dev py-test-restic` after `./dev test`, so the
    restic tests are not skipped there; role tests live in `test_recovery_admin.py` (no
    restic).
22. **Recovery hold** (owner decision of 11 Dec: a central rebuilt from the catalog keeps rounds
    and clean-up suspended until an administrator confirms that the old central is off). One
    mechanism, `recovery/hold.py`:
    - **State.** The setting `recovery.hold` = `{since, snapshot (16 hex), catalog_created_at}`,
      inserted by `_rebuild` in the same transaction as the restore (a crash right after the
      restore still starts held; a failed restore sets nothing). Settings under `recovery.` are
      not exported (Resolved 2), so a catalog copy never carries the hold, and releasing it is
      not a configuration change (Resolved 10). No migration.
    - **Hook.** Every part asks `Runtime.recovery_hold` (`RecoveryHold.held(db) -> bool`, read
      in the caller's transaction). Default: `SettingHold` (reads the setting), so no wiring
      step can leave a restored central unheld; tests substitute it. Stage 8's
      `Runtime.rounds_hold` / `schedule/hold.py` became this hook.
    - **Rounds (stage 8, Resolved 33 there).** Unchanged behaviour: runs that come due are
      recorded `skipped` with reason `recovery_hold` (audited, `round_skipped` alert, no
      heartbeat ping, never started late); "run now" answers 409 `recovery_hold`; a round item
      whose backup request is refused by the hold ends `skipped` `recovery_hold`.
    - **Backups (stage 6).** `BackupService.request` refuses every request with 409
      `recovery_hold` ("back up now" included; nothing stops a stack meanwhile), except the
      safety copy of a restore (`parent_id` set: it runs under the restore's locks). A restic
      lock a backup finds (exit 11) is not removed while held (`_unlock`): it may be a live
      lock of the old central or of one of its nodes; the backup fails as locked.
    - **Maintenance (stage 9).** `request_forget`, `request_prune`, `request_check` and
      `run_now` (manual pass) refuse with 409 `recovery_hold`; the routes that spend a step-up
      code (delete a copy, delete an unknown snapshot) ask first (`refuse_if_held`), so a
      refusal leaves the code usable; the after-round forget is not queued. An open pass stays
      `waiting_for_rounds` while held (its forget, prune and checks: a whole window job holds
      the repository lock across the three, and nothing touches the repositories before the
      confirmation); windows that come meanwhile merge into it, and it starts at the first tick
      after the confirmation. Any job already queued (forget, prune, check, window, catalog) is
      deferred like a busy repository (reason `recovery_hold`) and skipped at its give-up time.
      Checks are suspended too although the decision names only clean-up: `restic check` takes
      the repository lock, and on a lock it finds (exit 11) the stale-lock procedure runs
      `unlock --remove-all`, which could remove a live lock of the old central (a prune in
      progress) or of one of its nodes.
    - **Catalog copies (this stage).** None is written while held (nor are old versions
      forgotten and pruned): the old central may still write and prune the same catalog
      repository. Due copies are dropped; "copy now" answers 409 `recovery_hold`; the
      confirmation asks for a copy at once.
    - **Restores (stage 10)** are allowed: they are what a recovery is for, and each one this
      central starts is an explicit administrator action (typed name and step-up where the
      stage asks for them).
    - **Work that came with the catalog** was asked of the old central, which may still be
      running it. An operation "came with the catalog" when it was created before the cutoff
      `RecoveryHold.cutoff(db)`: the later of `since` and `catalog_created_at` (the old
      central's rows carry its clock). While held:
      - a backup queued in the catalog (manual, of a round, or the safety copy of a restore of
        the catalog) is not sent: the re-check before sending (`BackupService._recheck`) ends
        it `skipped` `recovery_hold` (a round item takes that reason); the backup sweep closes
        the parent-less ones whose node stays away the same way, so none goes out after the
        confirmation;
      - a restore open in the catalog ends `failed` `recovery_hold` with no forward or
        rollback step on the nodes (`RestoreService.close_inherited`, right after the restore
        from the catalog and at every start; `_advance_once` closes one a sweep reaches
        first). Its queued children and the standalone children queued in the catalog (a
        remnant stop, "start anyway", a plan's checks) end `failed` `central_restarted`
        unsent (`_child_problem` guards the dispatch too); a child the old central had sent
        stays unknown until its node reports it, and the closed restore takes no step from
        it. Its stack may be left stopped: "start anyway" is offered. When the node had
        accepted its in-place write (`step == "data"`, `data_written`), every target is
        recorded in `partial_write` and the alert `restore_data_failed` is raised with
        variant `stopped` (stage 10 point 67): no start follows, the old central may still be
        running that restore;
      - a remnant found running on the node a restore moved it from is alerted (variant
        `held`) but not stopped (stage 10 point 31);
      - the periodic metadata retry and orphan scan (stage 6) wait: they write to and lock
        the repositories. A safety copy made during the hold still writes its metadata;
      - right after the restore from the catalog the open maintenance operations end as at a
        restart (`MaintenanceService.recover`); the restic unlock that this schedules runs
        only with the next forget or check, both suspended while held.
    - **Alert.** `recovery_hold` (stage 7, high, lasting, key `recovery`, param `since`):
      raised after the restore and at every start while held (not counted again when open),
      closed by the confirmation.
    - **API.** `GET /api/v1/recovery/hold` (admin) → `{held, since, catalog_created_at}`;
      `POST /api/v1/recovery/hold/confirm` (admin, step-up code) removes the setting, closes
      the alert, audits `recovery.hold_release` (detail: `since`, `catalog_created_at`) and
      triggers a catalog copy; when not held it answers `{held: false}` without spending the
      code. The setting is removed by a `DELETE` whose row count decides, before the code is
      spent and in the same transaction: a second simultaneous confirmation deletes nothing,
      rolls back (its code stays unspent, no second audit entry) and answers `{held: false}`. The scheduler and the maintenance pick the change up at their next tick.
    - **Web.** Every page of the shell shows administrators a warning notice (polled every
      60 s, background requests) with "The old central is off", which opens the step-up
      dialog; observers neither see nor ask for it. The restore wizard's last page says that
      the central starts suspended. The error code `recovery_hold` has its own text everywhere.

## Verified (restic 0.20.0, `restic/restic:0.20.0`, local repository, 10 Dec)

- Missing repository: `snapshots` exits 10; wrong password: exits 12 (also D3).
- `backup --stdin --stdin-filename ferryway-catalog.json` stores path `/ferryway-catalog.json`;
  `dump <id> /ferryway-catalog.json` returns the bytes unchanged.
- `snapshots --json --tag ferryway-catalog` lists snapshots of every host (a snapshot written
  with `--host other-host` was listed), each with `id`, `time`, `hostname`, `tags`.
- `forget <id> <id>` removes exactly those snapshots; `prune` then exits 0 (with `--no-cache` it
  warns that it may be slow).

## Module layout (`central/src/ferryway_central/recovery/`)

| Module | Content |
| --- | --- |
| `restic.py` | `RepositoryLocation`, `Restic` runner, exit-code errors, safe stderr |
| `catalog_format.py` | export of the database to the JSON document, validation, load into a schema |
| `locations.py` | destination kinds → location (`local` built in), catalog targets provider |
| `copier.py` | `CatalogCopier`: copy to every target, retention, triggers, state, audit hook |
| `restore.py` | find the newest catalog, rebuild the database, post-restore steps |
| `compare.py` | differences, probe, expected-repository providers, stored report |
| `hold.py` | recovery hold after a restore: state, `RecoveryHold` hook, alert, release (Resolved 22) |
| `api/recovery.py` | wizard restore endpoints and admin recovery endpoints |

Single-line edits outside the new modules: `api/__init__.py` (router), `app.py` (copier task),
`runtime.py` (copier field), `security/keys.py` (catalog password), `./dev` (two new
functions). Small edits: `db/engine.py` (deferred read option), `SettingsView.vue` (panel),
`.github/workflows/ci.yml` (restic step).

## Open questions

Owner (defaults adopted, work continues):

1. Should the audit log travel in the catalog? Default: yes (history kept after a loss).
2. The 5-minute / 30-minute delays for configuration changes. Default as stated.

3. ~~Should a restored central pause catalog copies and scheduled work until an admin confirms
   that it replaces the old one?~~ Answered by the owner on 11 Dec: rounds and clean-up stay
   suspended until an administrator confirms that the old central is off (Resolved 22).
   Defaults adopted for what the decision does not name: backups by hand, integrity checks
   (by hand too: they may remove restic locks) and catalog copies are suspended too; restores
   are allowed.

Technical: none blocking. Stage 5 must register its destination kinds and catalog targets;
stage 6 the expected copies; stage 8 must call `notify_round_finished()`.

Integrator notes:

- The restore form (`RestoreInstallation.vue`) lists every registered kind but sends only
  `params.path`; stage 5 kinds need their own fields there.
- Configuration changes are noticed through the ORM `after_insert` event of `AuditEntry`; an
  audit row written with a Core `insert()` does not trigger a copy.
- Several tracks add migrations with `down_revision = "0003"`: until they are merged into one
  line, `upgrade head` (also in the restore) fails with multiple heads.

Integration on the main line (stages 5, 6 and 11 together):

- `destinations/recovery_link.py` (installed by the application at startup) registers the stage 5
  kinds reached through rclone (`smb`, `sftp`, `ftp`, `s3`; restic on
  `rclone:DEST:<root>/<folder>` with the destination settings in the child environment only)
  and the destinations provider (enabled primary destinations: the catalog repository is
  `<root>/catalog` on each). `local` keeps this stage's own kind (the same folder).
- Expected repositories of the comparison: the initialised stage 5 repositories, with the data
  and metadata snapshot ids of the stage 6 copies.
- The catalog format gains the column type `float` (stage 6 `backup_copies.duration_s`);
  `data_grants` is excluded from the catalog (grants of the old central never apply to the
  restored one).
- The restore wizard offers only the kinds its form has fields for (`local`): a destination of
  another kind is restored from a folder where its root is reachable (for example the share
  mounted into the central container). Forms for the stage 5 kinds in the wizard are open.
- Still open: `notify_round_finished()` from the scheduler (stage 8), the stage 7 alert hook.
