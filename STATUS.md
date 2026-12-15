# Ferryway – status

Last updated: 2026-12-13

## State
Phase 1. Stages 0–4 done. Stages 5, 6, 7, 8, 9, 10 and 11 built in parallel tracks and
integrated on `main` (11–13 Dec, not pushed), with the new sidebar navigation and blue theme.

## Done
- Stage 0: 12 checks of external tools, `spikes/stage0/REPORT.md`.
- Stage 1: repository skeleton, `./dev` (toolchains in containers), CI workflow file.
- Stage 2: database + migrations (SQLite, PostgreSQL), master key + HKDF keys + encrypted columns,
  private CA, setup wizard with setup code, users with mandatory TOTP, sessions, roles, step-up,
  lockout, audit log, expiry, single instance, security headers; web UI for setup, login, users,
  audit, settings (en/it); `tools/recover` derivation with shared vectors. 194 Python tests
  (SQLite), 192 (PostgreSQL), 46 web tests. Design: `docs/dev/stage2-design.md`.
- Owner decisions of 10 Dec recorded in the private specification (local only).

- Stage 3: agent channel behind Caddy (client certificates), one-time enrolment tokens (strictly
  single use, owner decision), 90-day node certificates with renewal, revocation, protocol
  negotiation, heartbeats; Go agent with CA pinning, reconnect, renewal rollback, Docker health;
  Nodes page; deploy files; `./dev e2e` and `./dev e2e-ui` (Playwright). 244 Python tests (SQLite),
  242 (PostgreSQL), 63 web tests. Design: `docs/dev/stage3-design.md`.
- Public docs: `docs/architecture.md`, `docs/security.md`. Stage 4 tool checks: `spikes/stage4/`.

- Stage 4: inventory, definitions (config-hash drift, include/exclude), Portainer instances and
  agent installation through Portainer. Design: `docs/dev/stage4-design.md`.
- Integration of 11 Dec (`main`, one Alembic line 0001–0006):
  - Stage 5: destinations (local/NFS, SMB, SFTP, FTP/FTPS, S3), supervised `rclone serve
    restic` per destination behind Caddy, repositories, data grants checked per request.
    `docs/dev/stage5-design.md`.
  - Stage 6: backup, agent side (journal, stop/copy/restart, health rule, service container
    with restic) and central side (queue, locks, preparation, results, copies, metadata
    snapshot, orphan scan, Activity page). Stage 5 grants and a stage 5 adapter
    (`destinations/backup_storage.py`) are wired in. `docs/dev/stage6-design.md`.
  - Stage 10, agent side: the `restore.*` operations; one long-operation slot per node shared
    with the backup. The central side of the restore is not built. `docs/dev/stage10-design.md`.
  - Stage 11: catalog copy to every enabled destination (`<root>/catalog`), restore of an
    installation from the setup screen, comparison report. `docs/dev/stage11-design.md`.
  - Images: central with restic 0.20.0 and rclone 1.76.1 and a `/ferryway` tmpfs; agent with
    restic 0.20.0 and Compose 5.8.0.
  - Checks passed on the integrated `main`: py-lint, py-test (+restic), py-test-pg, py-test-data,
    go-lint, go-test, go-it, go-integration-backup, go-it-restore, web-test, web-build, images,
    e2e, e2e-ui.
  - `./dev e2e` now runs real backups after stage 4 (`tests/e2e/backup.py`, about 8 of its
    15 minutes): acceptance tests P4 (manual part), P5, P6 (agent kill and node power loss),
    P7, P8, P9 and the data part of P3, on a local-folder and an SFTP destination, files checked
    by restoring with plain restic. One product bug surfaced and is fixed: the operation page
    stopped polling while the central's metadata step still ran. The node engines now keep
    `/run` on a tmpfs (a killed engine did not start again otherwise).

- Fixer pass after the integration review (11 Dec): host-access rule of the recreate
  (shared namespaces and volumes of outside containers, file secrets and configs, custom
  seccomp/AppArmor profiles), data restore into host directories (no device nodes or
  setuid files), restore ids kept on disk, copies a node cannot fake (reused or unverified
  snapshot ids, metadata snapshots adopted only when their content is the central's, orphan
  scan over every snapshot), post-restore start of the destinations and recovery of backups,
  pinned SFTP key in the restore wizard, secrets typed again after a key or CA change, row
  locks on PostgreSQL, admission window 180 s, step messages as translated codes. Designs:
  stage 6 items 30–33, stage 10 points 24 and 29.

- Integration of stage 7 and the web UI track (12 Dec, `main`, Alembic line 0001–0008):
  - Stage 7: alerts (16 events of the specification plus `catalog_copy_failed`), dedupe and
    "resolved" messages, Telegram and generic webhook channels (HMAC), retries, health endpoint
    `/api/v1/health`, heartbeat ping sender (for stage 8), Alerts page. `docs/dev/stage7-design.md`.
  - Web UI: sidebar with groups (Overview; Work; Infrastructure; System), collapsible, drawer on
    phones, own blue `--fw-*` tokens with a contrast test; Alerts entry with the unread count.
  - Wired: stage 6 backup hooks (raise and resolve), unknown outcome (alert worker), unknown
    copies, catalog copy failures (stage 11), node and certificate events, failed sign-ins.
    Revision `0008`: unique index on backup copies (repository, data snapshot).
  - Review fixes (12 Dec): closing messages say why ("resolved", "closed by an administrator",
    "no longer monitored"), failure reason and operation link in messages and on the alert
    page, whole-address rule for stored channel secrets, 12 s overall request deadline,
    `retry_after` validated, dead channels no longer block a run, round summary grouped by
    outcome (`RoundStack.outcome`, for stage 8), acknowledged unknown copies, race fixes.

- Integration of stage 8 (13 Dec, `main`, Alembic line 0001–0009):
  - Stage 8: backup rounds (ordered stacks, time, days, zone), scheduler with missed and
    stalled runs recorded skipped, one lane per node and at most `max_parallel_nodes` lanes,
    run now, cancel, end-of-run summary, heartbeat ping, after-run hooks (stage 11 catalog
    copy); Rounds pages and a Rounds section on the stack page. `docs/dev/stage8-design.md`.
  - Wired: stage 7 alerts through `notify/schedule_hooks.py` (savepoint per alert), the stage 7
    ping sender and URL rule, the scheduler loop under the health check, `skipped_*` reason
    texts. Revision `0009`: the round tables.

- Integration of stage 9 (13 Dec, `main`, Alembic line 0001–0010):
  - Stage 9: per-stack retention with an installation default, forget by snapshot id after
    each round and in the weekly window, prune, weekly rotating integrity check (8 subsets,
    full read on demand), catalog repositories checked too, unknown snapshots stored,
    acknowledged or deleted, pins, maintenance passes; Retention tab, Settings → Maintenance,
    repository maintenance on Destinations. `docs/dev/stage9-design.md`.
  - Wired: stage 7 alerts through `notify/maintenance_hooks.py` (`integrity_check_failed`
    with reason and number of errors, a catalog variant without a stack, `unknown_copy` and
    its close hook; one alert per unknown snapshot between stages 6 and 9), the forget as
    stage 8's first after-run hook, the window waiting for rounds, maintenance loops under
    the health check. One repository lock: stage 6's stale-lock unlock now also takes the
    in-memory layer. Revision `0010`.
  - SQLite connections open shielded from cancellation (the random "unclosed database"
    warning of the full suite).
  - P14 (8 months, about 17 minutes) is marked `slow` and left out by default
    (`./dev py-test-restic -m slow tests/test_retention_p14.py`).

- Integration of stage 10, central side (13 Dec, `main`, Alembic line 0001–0011):
  - Stage 10: restore plans and checks, modes 1 (in place, safety copy), 2 (new volumes) and
    3 (whole stack on another node: origin held, rollback, identity switch, remnants stopped
    again), Portainer route, central restart recovery; agent `stack.stop` / `stack.start` with
    holds, `restore.data.check`, `restore.stack.check`, results in the journal; wizard,
    progress page, Restore menu page. `docs/dev/stage10-central-design.md`.
  - Wired: stage 7 alerts through `notify/restore_hooks.py` (`stack_not_restarted` with a
    restore variant and reason, `stack_restarted`, the new one-shot
    `stack_running_on_left_node`), stage 9 keeps the copies of started restores
    (`copies_in_use`), the restore's repository locks taken under the repository row lock like
    maintenance's, restore sweep under the health check. Restores section on the stack page,
    "Restore" per copy, restore links on the Activity and operation pages. Revision `0011`.

- End-to-end proofs of wave B (13 Dec, `./dev e2e`, `tests/e2e/rounds.py`, `restore.py`):
  - Rounds: P4 (scheduled part), P11 (two stacks of a node never down together, Docker
    events, with a parallel node as positive control), heartbeat (success address once, never
    the failure address), stage 9 forget after the round (checked with restic), P10 (central
    off at the round time: run `skipped` `central_off`, `round_skipped` alert, failure address
    once, nothing started late).
  - Restore: P12 (mode 1: type, mode, owner, time, SHA-256 and links of every file back to the
    copy), mode 2 (new volumes, stack untouched), P13 by the agent's Compose route (new node,
    no Portainer) and by the Portainer route (Portainer CE in the arrival engine).
  - P14 (`-m slow`) passes on `main` (18.5 minutes).
  - Fixed: the Portainer route sent its health check before Portainer had deployed the stack
    (Portainer 2.45 answers the create first); a completed mode 3 rollback showed as failed.
  - Browser test: a round made in the editor, Restore and Activity pages, Italian labels.

## Overnight plan (10–11 Dec)
- Wave A (parallel, separate worktrees): stage 5 destinations + data path; stage 7 alerts
  (web, Telegram, webhook, heartbeat ping); recovery tool end to end.
- Wave B: stage 6 backup (needs 5).
- Wave C (parallel): stage 8 schedules, stage 9 retention + integrity, stage 10 restore,
  stage 11 catalog copy + recovery; one integrator merges them in order (migration chain).
- Wave D: stage 12 closing (leak test, i18n audit, headers, full e2e, docs, local images).
- Prepared on branch `prep-stage5`: stage 5/6 designs and tool checks, retention and schedule modules.
- Owner questions collected locally, work continues with the stated defaults.
- 11 Dec: stages 5, 6, 10 (agent) and 11 integrated on `main`; stage 7 waits on its track.

## Next steps
1. `destination_almost_full` wiring. Acceptance tests still without an end-to-end run: P15
   (database rebuilt from key and destination, agents reconnect), P16 (partial: the backup
   test derives the password as the offline tool does and restores with plain restic, the tool
   itself is not run), P17 across every page (partial: leak checks in the API test), P18.
2. Agent-written definition in the backup (stage 10 design point 48), and the safety copy's
   downtime-estimate warning (needs size reads).
3. Restore wizard fields for the SMB, SFTP, FTP and S3 kinds (only folder destinations now).
4. Stage 12 closing (`agent_outdated` wiring, `master_key_check_due`).

## Before version 0 (repo goes public)
- README, `docs/` (architecture, security, recovery), user manual, installation guide. Written
  stage by stage, final pass in stage 12.
- Landing-page content and graphics brief: local only, never pushed.

## Open points
- Message format: Protocol Buffers (spec proposal) adopted.
- Docker Engine 28 as minimum: not tested yet (only 29.10).
- Apprise: not assigned to any phase.
- C7 (macvlan) tested on one host only.
- SECURITY.md: response time and supported versions to define before the first release.
- Client IP behind the user's reverse proxy: `FERRYWAY_TRUSTED_PROXIES` must be set at deploy.
- PostgreSQL: no automatic copy before schema migrations yet (only a warning).
- Central-wide sign-in cap (300 per 15 min) set by the stage 2 fixer: may need an owner decision.
- A restored central writes and prunes catalog copies on the real destinations at once (stage 11
  open question 3, default: no pause); to be confirmed.
- Repository lock: one mechanism in two layers since the stage 9 integration (stage 9 design,
  integration item 6); catalog repositories use the copier's per-target lock.
- The central never sends `repository_unreachable_grace_s`: the agent's 5-minute default
  applies (a node cut off from the central is bounded by min(5 min, downtime limit)).
- `./dev py-test`: intermittent "unclosed database" ResourceWarning in
  `test_nodes.py::test_pending_certificate_activated_on_connect` (also on the pre-integration
  `main`: 1 run of 4), and an occasional stall at the teardown of a `test_nodes.py` test (1 of
  3 targeted runs and 1 of 2 full runs on 12 Dec; a stall was also seen on 11 Dec): the
  thread dump shows the test client's event loop cancelling its last tasks without end. Cause
  not established; stage 7's monitor and alert worker now stop between runs.
- Stage 10 integrator notes still open: 0 (stop/start operations), 2 (restore results in the
  journal; accepted ids are now kept on disk), 5 (log lines), 6 (shared health rule), 10
  (agent-written definition).
- A stack with nothing to copy gets a definition-only copy (owner decision of 11 Dec; stage 6
  design item 31); it restores as a whole stack only. Retention always keeps the newest copy
  with data (`last_with_data`), and an in-place restore whose safety copy would hold no data
  shows the red `safety_copy_impossible` check (the user may skip the safety copy).
- A restore never writes into containerd's data directory nor below it (read-write); a bind
  there is restored into a new volume (stage 10 design point 19).
- Recovery hold (owner decision of 11 Dec) done: a central rebuilt from the catalog keeps
  rounds, backups, forget/prune, checks and catalog copies suspended until an administrator confirms
  that the old central is off (stage 11 design, Resolved 22; `Runtime.recovery_hold`). Work
  open in the restored catalog is not resumed while held: queued backups end skipped, open
  restores end failed with no step on the nodes, remnants are alerted but not stopped, the
  metadata retry and orphan scan wait.
- Destination change of a stack with copies (owner decision of 11 Dec) done: move (restic copy,
  read-back, switch, removal of the old copies) or keep, chosen every time
  (`docs/dev/destination-change-design.md`). A change open in the restored catalog ends failed
  `recovery_hold` with no restic command, and no move starts while held. An emptied destination
  can be deleted, its repository rows with it. Open: `destination.change` operations are not
  purged after 180 days; copy speeds on remote destinations not measured.
- Alert events without a row in the specification: `catalog_copy_failed` and
  `recovery_hold` (severity high by default); destination down, repository missing and password mismatch only surface as
  `backup_failed` / `catalog_copy_failed` (owner questions).
