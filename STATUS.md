# Ferryway – status

Last updated: 2026-12-10

## State
Phase 1. Stages 0–2 done and pushed to the private repo `gaep90/Ferryway`. Stage 3 (agent
channel, enrolment, certificates) in progress.

## Done
- Stage 0: 12 checks of external tools, `spikes/stage0/REPORT.md`.
- Stage 1: repository skeleton, `./dev` (toolchains in containers), CI workflow file.
- Stage 2: database + migrations (SQLite, PostgreSQL), master key + HKDF keys + encrypted columns,
  private CA, setup wizard with setup code, users with mandatory TOTP, sessions, roles, step-up,
  lockout, audit log, expiry, single instance, security headers; web UI for setup, login, users,
  audit, settings (en/it); `tools/recover` derivation with shared vectors. 194 Python tests
  (SQLite), 192 (PostgreSQL), 46 web tests. Design: `docs/dev/stage2-design.md`.
- Owner decisions of 10 Dec recorded in the private specification (local only).

## In progress
- Stage 3: `docs/dev/stage3-design.md`; full channel schema in `proto/`.

## Next steps
1. Stage 3 commit after e2e (`./dev e2e`, `./dev e2e-ui`).
2. Stage 4: inventory, stack discovery, definitions, Portainer instances, agent install via Portainer.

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
