# Contributing

External contributions are not accepted yet: the contributor agreement is still being defined.
Issues and discussion are welcome.

## Rule on Arkeep

Ferryway is written from scratch. No code, user-interface text or documentation from the
Arkeep project may enter this repository, neither copied nor translated. Work from ideas,
described in your own words.

## Ground rules

- No value specific to a real installation in code, tests or docs (addresses, names, gateways).
  Examples use invented values (`example.test`, RFC 5737 addresses).
- Secrets (passwords, keys, stack definitions) never appear in logs, error messages, tests or commits.
- Behaviour of restic, rclone, Docker, Compose and Portainer is checked against official
  documentation or with a test; cite the source in the code or in `spikes/`.
- Every change passes `./dev lint` and `./dev test`.
- Code, comments, commit messages and repository docs are in English.

## Branding

- `branding/` is the source of the logo, icons and illustrations; [its README](branding/README.md)
  says which file goes where, the colours and the minimum sizes. Edit the SVG there, then copy
  the result to where the app uses it:
  - `web/public/`: favicons, Apple touch icon, install icons (from `branding/icons/`), next to
    `manifest.webmanifest`;
  - `web/src/assets/brand/`: the compact symbol and the wordmark of the app header (from
    `branding/logo/`);
  - `web/src/assets/illustrations/`: setup, sign-in, empty states, errors and restore (from
    `branding/app/` and `branding/extra/app/`), listed in `web/src/lib/illustrations.ts`.
- `-light` files are drawn for light backgrounds and `-dark` files for dark ones; the app picks
  the one of the current theme.
- The GitHub social preview (`branding/github/social-preview.png`) and the organisation or
  account avatar (`branding/github/avatar.png`) are not read from the repository: upload them
  by hand in the GitHub settings (repository Settings, General, Social preview; profile or
  organisation settings for the avatar).
- The app bundles its typefaces from the pinned `@fontsource-variable/inter` and
  `@fontsource-variable/space-grotesk` packages (`web/src/fonts.css`, latin and latin-ext only):
  Inter for text, Space Grotesk for headings. Both are under the SIL Open Font License 1.1;
  the licence texts are in `branding/licenses/`.

## Repository layout

| Path | Content |
| --- | --- |
| `central/` | Python application (FastAPI): API, scheduler, catalog, migrations, tests |
| `agent/` | Go agent |
| `web/` | Vue 3 web interface and its message catalogs |
| `proto/` | Agent channel schema, shared by the Go and Python code |
| `deploy/` | Dockerfiles and the Compose file of the central |
| `tools/recover/` | Offline recovery tool |
| `docs/` | Installation guide, user manual, architecture |
| `spikes/` | Checks of the external tools Ferryway relies on |

## Python test suites

The Python suites (`./dev py-test`, on PostgreSQL `./dev py-test-pg`, with real restic
`./dev py-test-restic`, and their variants) run in parallel worker processes (pytest-xdist).
Each worker has its own temporary directories, SQLite files, PostgreSQL databases (one
throwaway server, a database per test) and local ports.

| Variable | Effect |
| --- | --- |
| `FW_TEST_WORKERS` | Number of worker processes; default two thirds of the CPUs, at least 1 and at most 4. `FW_TEST_WORKERS=1` runs the tests in one process, as needed for `-s` or `--pdb`. |
| `FW_TEST_GC_PROBE` | A file path under the repository (for example `.cache/gc.log`): every full garbage collection longer than 1 s is logged there with its test, the heap size and the worker; every 100 tests of a worker a heap line is added. Off by default. |
| `FW_TEST_PREFIX`, `FW_TEST_NAME_PREFIX` | Prefix of the throwaway containers and networks of `py-test-pg-prefixed` and the restic commands, for jobs sharing one Docker Engine. |
