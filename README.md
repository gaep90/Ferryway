# Ferryway

Self-hosted backup, restore and migration of Docker stacks and standalone containers across a
few nodes.

A **central** (Python, FastAPI) schedules work, holds the catalog and writes encrypted
backups to destinations. An **agent** (Go) on each Docker node runs a closed set of
fixed operations: inventory, stop/start a stack, back up, restore. The **web UI** is Vue 3.

> Status: early development (phase 1: nodes, agents, backup, restore). Not usable yet.

## Documentation

- [Installation guide](docs/install.md)
- [User manual](docs/manual.md)
- [Architecture](docs/architecture.md) and [security model](docs/security.md)

## Repository layout

| Path | Content |
| --- | --- |
| `central/` | Python application: API, scheduler, catalog, migrations, tests |
| `agent/` | Go agent |
| `web/` | Vue web UI and message catalogs |
| `proto/` | Agent channel schema, single source for Go and Python |
| `deploy/` | Compose files, images, configuration examples |
| `tools/recover/` | Offline recovery tool |
| `docs/` | Installation, usage, architecture, security, recovery |
| `spikes/` | Throwaway checks of external tools (restic, rclone, Docker, Compose, Portainer) |

## Development

Only Docker and bash are needed on the host; toolchains run in pinned containers.

```sh
./dev help        # list commands
./dev test        # Python, Go and web tests
./dev lint        # ruff, mypy, go vet, gofmt
./dev proto       # regenerate protocol code from proto/
./dev e2e         # end-to-end test with real containers (tests/e2e/README.md)
./dev e2e-ui      # the same stack driven by a browser (Playwright)
```

## License

Not yet published.
