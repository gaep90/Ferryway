# Stage 2 design – central foundations

Contract for the stage 2 implementation. Source of truth for behaviour remains the project
specification; this file fixes the technical details so parallel work stays consistent.

## Scope

Database and migrations, master key and derived keys, encrypted columns, private CA,
first-install wizard (backend + UI), users with mandatory TOTP, server-side sessions,
roles, step-up re-authentication, audit log, table expiry, single running instance,
security headers. Not in scope: agents, destinations, backups (later stages).

## Python layout (`central/src/ferryway_central/`)

| Module | Content |
| --- | --- |
| `config.py` | `Settings` (pydantic-settings, prefix `FERRYWAY_`): `data_dir` (default `/data`), `database_url` (default `sqlite+aiosqlite:///{data_dir}/ferryway.sqlite`), `master_key_file` (default `{data_dir}/master.key`), `cookie_secure` (default `true`), `listen_host`, `listen_port` (8080) |
| `ids.py` | `uuid7()` → `uuid.UUID` (RFC 9562 version 7), monotonic within a process |
| `db/engine.py` | async engine/session factory (SQLAlchemy 2 async; `aiosqlite` or `psycopg` async). SQLite: WAL, `foreign_keys=ON`, `secure_delete=ON` |
| `db/models.py` | ORM models below; `Base` with `id: UUID` (uuid7) primary keys, `created_at` UTC |
| `db/migrations/` | Alembic env + versions; same schema for SQLite and PostgreSQL (`render_as_batch` for SQLite) |
| `db/backup.py` | copy of the SQLite database before migrating (sqlite3 backup API) into `{data_dir}/backups/` |
| `security/keys.py` | master key generation, encoding, file I/O, HKDF derivations |
| `security/crypto.py` | AES-256-GCM column encryption helpers |
| `security/pki.py` | private CA and certificate issuing |
| `security/passwords.py` | Argon2id hashing (argon2-cffi), policy min 12 chars |
| `security/totp.py` | TOTP (pyotp), replay protection, recovery codes |
| `auth/` | sessions, login/MFA flow, lockout, dependencies (`current_user`, `require_admin`, `require_step_up`), CSRF check |
| `audit.py` | `record(...)` append-only writer, query, export, purge |
| `settings_store.py` | typed key/value settings in DB |
| `instance.py` | single running instance lease |
| `setup/` | setup code, wizard state machine and API |
| `api/` | routers under `/api/v1` |
| `web/headers.py` | security headers middleware |
| `app.py` | factory, lifespan: migrate → load key (or setup mode) → lease → serve |

## Keys

- Master key: 32 random bytes (`secrets.token_bytes`). Text form: RFC 4648 base32 without padding,
  upper case, grouped by 4 characters with `-` (52 chars → 13 groups). Parsing ignores case,
  spaces and dashes. File: text form + newline, mode `0600`, written atomically; refuse to start
  if the file is group/world readable.
- HKDF-SHA256 (`cryptography`), no salt, length 32, `info` labels (UTF-8):
  - `ferryway/v1/db-secrets` → AES-256-GCM key for encrypted columns
  - `ferryway/v1/catalog` → catalog backup key (stage 11)
  - `ferryway/v1/repo-password/<repository-uuid-lowercase>` → restic password, encoded base64url without padding
- Test vectors: `testdata/key-derivation-vectors.json` at repo root (master key text, label, expected hex
  / password). Used by Python tests and by `tools/recover` Go tests.

## Encrypted columns

Format: `0x01 | nonce(12) | ciphertext+tag`, stored as `LargeBinary`. AAD:
`"<table>:<column>:<row-uuid>"` so a value cannot be moved to another row/column. Helpers
`encrypt(key, plaintext: bytes, aad: str) -> bytes`, `decrypt(...)`. API schemas never expose
these columns.

## Models (stage 2)

- `User`: id, username (unique, case-insensitive), role (`admin` | `observer`), language (`en` | `it`),
  disabled, created_at. Identity only.
- `PasswordCredential`: user_id (unique), argon2 hash, changed_at.
- `TotpCredential`: user_id (unique), secret (encrypted), confirmed_at, last_used_step.
- `RecoveryCode`: user_id, code hash (argon2), used_at. 10 codes, shown once.
- `ExternalIdentity`: user_id, provider, subject (unique together) – empty, reserved for OIDC.
- `LoginState`: user_id, failed_count, locked_until.
- `MfaChallenge`: id, user_id, purpose (`login` | `enrol`), expires_at (5 min), attempts (max 5).
- `Session`: id, user_id, token_hash (sha256, unique), created_at, last_used_at, idle timeout 30 min,
  absolute max 12 h, ip, user_agent, revoked_at.
- `Setting`: key (pk), value (JSON).
- `AuditEntry`: id, at, actor (user id or `system`), actor_name, action (dotted, e.g. `user.create`),
  target, ip, outcome (`success` | `failure` | `denied`), detail (JSON, never secrets). No update path.
- `CertificateAuthority`: id, cert PEM, key PEM encrypted, created_at (one row).
- `InstanceLease`: id = 1, holder (uuid), heartbeat_at.

Expiry (configurable settings, defaults): audit 365 days, expired sessions/challenges 1 day after
expiry. `purge_expired()` runs at startup and hourly.

## Setup (first install)

- While no admin exists, the central is in setup mode. At startup it generates a setup code
  (128-bit, base32 grouped like the master key) and logs it once at WARNING:
  `Setup code: XXXX-...` – the only secret allowed in logs (owner decision 10 Dec). Kept in memory
  only (hash); a restart prints a new one. Wrong code: 5 tries per 15 min per IP.
- Wizard API (`/api/v1/setup/*`), every call carries header `X-Setup-Code`:
  1. `GET /setup/status` (no code needed) → `{mode: "setup" | "ready", step}`.
  2. `POST /setup/admin` {username, password} → creates admin (not yet usable) + TOTP enrolment:
     returns `otpauth` URI and secret.
  3. `POST /setup/admin/totp` {code} → confirms TOTP, returns 10 recovery codes (once).
  4. `POST /setup/master-key` → generates key, writes file, returns key text (once). Repeating the
     call after the file exists returns 409.
  5. `POST /setup/master-key/confirm` {groups: {index: text}} → the user retypes 2 groups chosen by
     the server (returned by step 4 as `confirm_groups`).
  6. `POST /setup/globals` {agent_host, agent_port, timezone (IANA), language} → settings.
  7. `POST /setup/finish` → creates the CA, leaves setup mode, invalidates the setup code, audit entry.
  Step order is enforced server-side. State lives in the DB so a restart resumes at the same step
  (except the master key text, never shown again).
- "Restore an existing installation" button is shown but disabled (stage 11).

## Auth

- Login: `POST /api/v1/auth/login` {username, password} → `{challenge_id, purpose}`; purpose `enrol`
  when the user has no confirmed TOTP (then also `otpauth`). `POST /api/v1/auth/mfa`
  {challenge_id, code} (TOTP or recovery code) → sets cookie, returns user. Same response time and
  message for unknown user / wrong password (argon2 dummy verify).
- TOTP: SHA1, 6 digits, 30 s, window ±1 step; reject a step ≤ `last_used_step` (replay).
- Lockout: 5 consecutive failures (password or code) → locked 5 minutes; audit `auth.locked`.
  Alert hook (stage 7) noted as TODO.
- Cookie `ferryway_session`: opaque 32-byte token, `HttpOnly`, `SameSite=Strict`, `Secure` unless
  `cookie_secure=false`, `Path=/`. Only its SHA-256 is stored.
- Idle timeout 30 min, absolute 12 h. `POST /auth/logout` revokes. Password change revokes all other
  sessions of the user.
- CSRF: every non-GET `/api/` request must carry `X-Requested-With: ferryway`; no CORS.
- Step-up: header `X-Ferryway-Totp: <code>` on sensitive requests; verified with replay protection.
  Stage 2 sensitive actions: create user, change role, disable user, reset a user's 2FA.
- Roles: `admin` everything; `observer` read-only (no definitions, no operations). Enforced by
  dependencies on every router.
- Endpoints: `GET /auth/me`, `PATCH /auth/me` {language}, `POST /auth/me/password`
  {current, new} + step-up, `GET /users`, `POST /users` (admin, step-up) → user must enrol TOTP at first
  login, `PATCH /users/{id}` {role, disabled} (admin, step-up), `POST /users/{id}/reset-2fa`
  (admin, step-up), `GET /audit` (admin; filters: actor, action, outcome, from, to; paginated),
  `GET /audit/export?format=csv|json` (admin).
- Every user action and auth event writes an audit entry; no secret, password, code or token in
  `detail`, logs or error messages.

## Single instance

At startup, after migrations: take the lease if empty or `heartbeat_at` older than 30 s; otherwise
exit with a clear error. Heartbeat every 10 s; release on clean shutdown. Works on SQLite and
PostgreSQL (row update with condition, no advisory locks).

## Security headers

`Content-Security-Policy: default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self';
object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'`,
`X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, `X-Frame-Options: DENY`,
`Cross-Origin-Opener-Policy: same-origin`, `Permissions-Policy: camera=(), microphone=(), geolocation=()`,
`Cache-Control: no-store` on `/api/`.

## Web UI

Pages: setup wizard, login (password then code, or enrolment with QR code), overview placeholder,
users (list, create, role, disable, reset 2FA with step-up dialog), audit (filters, export), settings
→ language. Every string in `en.ts` and `it.ts`. API client adds `X-Requested-With: ferryway`;
401 → login page. QR code rendered client side from the `otpauth` URI. No secret kept in stores
after use (master key and recovery codes cleared when leaving the step). Light and dark theme.
State not conveyed by colour only.

## Tests

- Python: unit tests for every module; API tests with `TestClient`; migration test upgrade/downgrade
  on SQLite; the same suite on PostgreSQL via `FERRYWAY_TEST_DATABASE_URL` (a `postgres:18-alpine`
  container started by `./dev py-test-pg`).
- A leak test: run the full API flow, then assert that no password, TOTP secret, recovery code,
  session token or master key appears in captured logs, audit `detail` or API responses (except the
  one-time responses listed above).
- Web: component tests for wizard, login, users; i18n completeness.
- Go: `tools/recover` derivation against the shared vectors.
