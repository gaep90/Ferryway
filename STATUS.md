# Ferryway – status

Last updated: 2026-12-10

## State
Phase 1. Stages 0–3 done and pushed to the private repo `gaep90/Ferryway`. Stage 4 (inventory,
definitions, Portainer) in progress.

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

## In progress
- Stage 4: `docs/dev/stage4-design.md` (owner decisions of 10 Dec: config-hash drift,
  include/exclude on volumes/binds/images, step-up for Portainer instances, standalone containers
  as backup units). Install guide and user manual being written.
  `./dev e2e` and `./dev e2e-ui` cover stage 4 (agents in Docker-in-Docker node engines,
  Portainer CE 2.45.5; `FW_PORTAINER_VERSION=2.39.9` for the other line).

## Overnight plan (10–11 Dec)
- Wave A (parallel, separate worktrees): stage 5 destinations + data path; stage 7 alerts
  (web, Telegram, webhook, heartbeat ping); recovery tool end to end.
- Wave B: stage 6 backup (needs 5).
- Wave C (parallel): stage 8 schedules, stage 9 retention + integrity, stage 10 restore,
  stage 11 catalog copy + recovery; one integrator merges them in order (migration chain).
- Wave D: stage 12 closing (leak test, i18n audit, headers, full e2e, docs, local images).
- Prepared on branch `prep-stage5`: stage 5/6 designs and tool checks, retention and schedule modules.
- Owner questions collected locally, work continues with the stated defaults.

## Next steps
1. Stage 4 commit after e2e.
2. Stage 5: destinations, rclone processes, repositories, data permission per request.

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
