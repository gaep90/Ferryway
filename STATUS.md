# Ferryway – status

Last updated: 2026-12-10

## State
Phase 1, stage 1 (repository skeleton) done. Next: stage 2 (central foundations).

## Done
- Read spec and Arkeep analysis (`docs/`, kept out of git).
- Phase 1 plan: stages 0–12.
- Owner decisions of 10 Dec recorded in the private specification (local only).
- Stage 0 choices (10 Dec, in decision log): Caddy proxy, Compose CLI plugin in agent image, versions restic 0.20.0 / rclone 1.76.1 / Portainer LTS 2.45.x+2.39.x / Docker >= 28, maintenance window Sunday 05:00.
- Stage 1: local git repo, `./dev` script (toolchains in containers: Python 3.13 + uv, Go 1.27, Node 24, protoc 36.2), central FastAPI skeleton, agent Go skeleton, Vue 3 UI with typed en/it catalogs (missing key fails `vue-tsc`), channel schema in Protocol Buffers with generated Go/Python code, README/CONTRIBUTING/SECURITY/CHANGELOG, CI workflow file. No LICENSE.
- Stage 0: 12 checks in `spikes/stage0/`, results in `spikes/stage0/REPORT.md`, rerun with `run-all.sh`.

## In progress
- Nothing.

## Next steps
1. Stage 2: DB schema and migrations (SQLite + PostgreSQL), master key and derived keys, encrypted secret columns, first-install wizard with setup code, users with mandatory TOTP, sessions, roles, audit log, table expiry.

## Open points
- Git author is a placeholder (`Ferryway Dev <dev@ferryway.invalid>`): set the real identity and rewrite authors before the first push.
- SECURITY.md: response time and supported versions to define before the first release.
- Message format (Protobuf or JSON): to decide in stage 3.
- Docker Engine 28 as minimum: not tested yet (only 29.10).
- Apprise: not assigned to any phase.
- C7 (macvlan) tested on one host only.
