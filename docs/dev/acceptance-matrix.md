# Phase 1 acceptance matrix (P1–P18)

The 18 phase 1 acceptance tests of the specification ("Fasi di sviluppo e criteri di
accettazione"), numbered P1–P18 in the order the specification lists them, with the automated
tests that prove each one, its status and what is still missing. The stage 12 design
(`stage12-design.md`, "Acceptance matrix") holds the plan for closing the gaps (scenarios S1–S11,
`[Pn]` tags, `./dev acceptance`); this file records where things stand.

Status as of the wave B integration (`main` b413dce, tag `decisions-base`) plus the stage 12
checks on `track-s12b`:

- **Proven**: automated tests cover the whole statement and passed in the last recorded run.
- **Partial**: automated tests cover part of the statement; the rest is listed under "Gaps".
- Results of `./dev e2e` and `./dev e2e-ui` are the last ones recorded in the wave B
  integration report (full `./dev e2e` passed on 8cdf2d0, `./dev e2e-ui` on 306fdec). The e2e
  suites were not run again for this file.

Where the suites run:

| Suite | Command | Contents |
| --- | --- | --- |
| Python, SQLite | `./dev py-test` | `central/tests/` |
| Python, PostgreSQL | `./dev py-test-pg` | same files, PostgreSQL |
| Python with real restic | `./dev py-test-restic` | adds the `needs_restic` tests (catalog copy, recovery, retention on a real repository with `-m slow`) |
| Data path | `./dev py-test-data` | `central/tests/test_data_path.py`: real restic and rclone through the deploy Caddyfile |
| Go | `./dev go-test`, `./dev go-it-restore` | `agent/...`, `tools/recover/...`; agent integration tests against Docker Engine 28 |
| Web | `./dev web-test` | `web/src/__tests__/` (Vitest) |
| End to end | `./dev e2e`, `./dev e2e-ui` | `tests/e2e/` (real central, Caddy, agents in their own engines, Portainer), `web/e2e/ui.spec.ts` (browser) |

## Matrix

| P | Acceptance test (specification) | Proven by | Status | Gaps |
| --- | --- | --- | --- | --- |
| P1 | A node enrols with the pasted command and through Portainer | E2E `tests/e2e/run.py` `test_stage3` (step 1: enrolment with the shown command, connected, heartbeat); E2E `tests/e2e/stage4.py` `test_portainer` (agent installed through Portainer on an agent environment, enrolled and linked; Portainer 2.45.5) | Proven | The other Portainer line (2.39.x, `FW_PORTAINER_VERSION=2.39.9`) has no run recorded in the wave B reports. Rerun on the final images (S1). Not tagged `[P1]`. |
| P2 | A used or expired token is refused | `central/tests/test_nodes.py::test_enroll_reused_wrong_and_expired_tokens` (reused, wrong, expired with a moved clock); E2E `run.py` `test_stage3` step 2 (the same token from a second agent is refused, no second node) | Proven | Tag only. |
| P3 | A revoked node loses the channel at once and can no longer read or write data | Channel: E2E `run.py` `test_stage3` (revoke, channel closed, a restarted revoked agent refused). Data: `central/tests/test_destinations_authz.py::test_p3_revoke_ends_grants_at_once`; `central/tests/test_data_path.py::test_route_p8_p9_p3_through_caddy` (`./dev py-test-data`); E2E `tests/e2e/backup.py` `check_p8_p9_p3_p5` (node D revoked during its copy: reads and writes refused with the real agent certificate, channel closed) | Proven | Tag only. |
| P4 | A scheduled backup stops the stack, makes the copy, restarts it and records the downtime | Manual part: E2E `backup.py` `check_p4` (stop, copy, restart, downtime, files checked with restic). Scheduled part: E2E `tests/e2e/rounds.py` `check_round` (a round at a real minute, 3 stacks, copy kind `scheduled`, downtime recorded); `central/tests/test_schedules_backup.py::test_run_now_backs_up_through_stage_6` | Proven | Rerun on the final images (S2). |
| P5 | Network unplugged during the copy: the stack restarts, the operation runs once | E2E `backup.py` `check_p8_p9_p3_p5` (agent and service container disconnected during the copy: the stack restarts by itself, one outcome after the reconnection, no second run) | Proven | Rerun on the final images (S4). |
| P6 | Node restarted during the copy: the stack restarts when the agent starts | E2E `backup.py` `check_p6` (agent killed, then the whole node engine killed and started: stack restarted at agent start, outcome `interrupted`, no leftovers); agent journal tests in `agent/internal/backup` | Proven | Rerun on the final images (S4). |
| P7 | Central off during the copy: the stack restarts, the outcome arrives when it is back | E2E `backup.py` `check_p7` (app and proxy stopped during the copy; outcome and the whole log arrive after the restart) | Proven | Rerun on the final images (S4). |
| P8 | A node can neither delete nor overwrite a copy | `test_data_path.py::test_route_p8_p9_p3_through_caddy` (raw DELETE, overwrite and `forget` refused through Caddy and append-only rclone); E2E `backup.py` `check_p8_p9_p3_p5` (node C with its real certificate, backup in progress: delete and overwrite refused, files unchanged) | Proven | Tag only. |
| P9 | A node cannot read the repository of another node's stack | `test_data_path.py::test_route_p8_p9_p3_through_caddy`; `central/tests/test_destinations_authz.py`; E2E `backup.py` `check_p8_p9_p3_p5` (nodes C and D both copying, each refused on the other's repository) | Proven | Tag only. |
| P10 | Central off at round time: round skipped, alert, no heartbeat | E2E `rounds.py` `check_p10` (central stopped across the round time: run `skipped` with reason `central_off`, `round_skipped` alert open, failure address called once, success address not called); `central/tests/test_schedules_scheduler.py` (runs skipped with `central_off` at startup, no success ping) | Proven | Rerun on the final images (S5). |
| P11 | Two stacks of the same node in the same round never run together | E2E `rounds.py` `check_round` (Docker events: node C's two stacks never down together, in the round's order; node D's stack overlaps, which shows the measurement sees overlaps); `central/tests/test_schedules_runs.py::test_lanes_by_node_one_operation_per_lane` (one operation per node lane) | Proven | Rerun on the final images (S2). |
| P12 | An in-place restore gives volumes identical to the copy, checked with file hashes | E2E `tests/e2e/restore.py` `check_p12` (SHA-256, type, mode, owner, time and link target of every file back to the copy; safety copy exists; stack healthy); `agent/internal/restore/integration_test.go` (`./dev go-it-restore`); `central/tests/test_restores.py` (orchestration) | Proven | Rerun on the final images (S6). |
| P13 | A restore on another node recreates a working stack, with and without Portainer | E2E `restore.py` `check_p13_agent` (Compose stack recreated on node E by the agent, healthy, identical files, next backup on node E into the same repository) and `check_p13_portainer` (stack created through Portainer on node E, healthy, identical files, linked); `central/tests/test_restores.py` (Portainer route, rollback) | Proven | Rerun for both node kinds on the final images (S7). |
| P14 | After 8 simulated months the copies of 7 daily, 4 weekly, 6 monthly remain | `central/tests/test_retention_policy.py::test_p14_eight_simulated_months` (pure plan, every `./dev py-test`); `central/tests/test_retention_p14.py::test_p14_eight_months` (real restic repository, `forget` by id and `prune`; `./dev py-test-restic -m slow`, about 18 minutes) | Proven | The real-repository run is marked `slow` and left out of the default suites: it must be run explicitly before a release. |
| P15 | Central database deleted, rebuilt from key and destination, agents reconnect | `central/tests/test_recovery_api.py::test_restore_an_existing_installation` and `::test_restore_starts_the_destinations_and_recovers_backups` (real restic, `./dev py-test-restic`: catalog read back with the master key, CA key and TOTP secrets unsealed, a node certificate accepted on the channel again); `central/tests/test_recovery_catalog.py`, `central/tests/test_recovery_copy.py` | Partial | No end-to-end run where the database of a running installation is deleted and the real agents reconnect on their own and the comparison report shows no differences (S9). |
| P16 | A volume is restored with only the offline tool and restic | `tools/recover` Go tests (`TestVectors`, `TestCatalogPasswordVectors`, `TestRepoPassword`, `TestErrorsNeverEchoTheKey`): the tool derives the same passwords as the central; the procedure in `docs/recovery.md` | Partial | The restore of a volume with the tool and plain restic is checked by hand only; no automated scenario (S8). |
| P17 | No password and no definition in logs, alerts and API responses | `central/tests/test_secrets_suite.py` (stage 12: one scanner over responses and request lines, formatted logs with tracebacks, standard streams, audit rows and exports, alert rows and rendered texts in every language, every database column, the raw SQLite file, the catalog export and written catalog copy, the fake tools' argument log, the receivers; flows: destinations with wrong passwords and invalid forms, Telegram and webhook channels with refusing, failing and unreachable receivers, a round with failure and success pings, backups with a password failure, an in-place restore whose data step fails, a restore to new volumes, catalog copies to a good, a wrong-password and an invalid destination); per-stage tests `test_leak.py`, `test_leak_stage4.py`, `test_destinations_api.py::test_no_destination_secret_leaks`, `test_alerts_api.py::test_channel_secrets_never_leak`, `test_schedules_api.py::test_ping_urls_write_only_and_never_leak`, `test_restores.py::test_leak_no_definition_or_secret_in_answers`; E2E `stage4.py` `check_leaks` and `backup.py` `check_leaks` (container logs, API answers) | Partial | The e2e collectors the stage 12 design lists are not all there: `docker inspect` of agents and service containers, agent state volumes (journal, log spools), `restic snapshots --json` metadata, the browser's storages and DOM after each wizard (S11). The per-stage tests keep their own allow lists; they are not yet moved onto the shared registry (`tests/leak_scan.py`). |
| P18 | Every screen is complete in English and Italian | `web/src/__tests__/i18n.test.ts` (key parity, no empty text, same placeholders, static keys defined); `web/src/__tests__/i18n-completeness.test.ts` (stage 12: both directions, every full key used in the source in both catalogs, every run-time key prefix has text in both); `central/tests/test_alerts_service.py::test_catalog_has_every_event_in_every_language` (alert texts); E2E `web/e2e/ui.spec.ts` (`./dev e2e-ui`: Italian interface step on part of the screens) | Partial | Codes the central sends and the UI turns into text (failure reasons, warnings, step names) are not checked against the catalogs from the central's side (design: generated `codes.json`). No raw-text check of templates, no pseudo-locale render test, no browser walk of every screen in both languages. |

## Notes

- No test is tagged `[Pn]` yet, so `./dev acceptance` (stage 12 design, Resolved 4) cannot
  build this matrix from the reports. Until it can, this file is the reference and must be
  kept in step with the tests it names.
- "Final images" means the images of the release candidate: the e2e scenarios above ran on
  development images built by `./dev`.
