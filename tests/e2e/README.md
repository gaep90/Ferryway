# End-to-end tests

Real containers, no mocks: the central and Caddy from `deploy/central/compose.yaml`, real agent
containers started with the command the central shows. Only Docker and bash are needed on the
host.

```sh
./dev e2e      # API test: tests/e2e/run.py api   (about 4-5 minutes)
./dev e2e-ui   # browser test: web/e2e/stage3.spec.ts through tests/e2e/run.py ui
```

## How it runs

1. The central and agent images are built locally as `fw-e2e-<id>-central` and
   `fw-e2e-<id>-agent` (`./dev images` with test tags) and removed at the end.
2. A runner image `fw-e2e-<id>-runner` is built from `tests/e2e/Dockerfile`: `python:3.13-slim`
   (API test) or the official Playwright image (browser test, same version as
   `@playwright/test` in `web/package.json`), plus the Docker CLI and the Compose plugin.
3. The runner gets the host's Docker socket and the repository mounted at its host path (so
   Compose resolves the bind mounts of `compose.yaml`), starts project `fw-e2e-<id>` with
   `compose.e2e.yaml` on top, and joins the project network.
4. Nothing is published on the host. Inside the network the app is `central.example.test:8080`
   and Caddy is `agent.example.test:8443` (the setup wizard stores that agent address, so the
   enrolment command works unchanged). The name `app` is not used in URLs: the `.app` top-level
   domain is on the HSTS preload list and Chromium would force HTTPS.
5. Agent containers run the shown `docker run` line with only these changes: container and
   state volume names get the `fw-e2e-<id>-` prefix, `--network` and a `fw-e2e=<id>` label are
   added, and the default image `ferryway-agent:dev` is replaced by `fw-e2e-<id>-agent`
   (`fwe2e.py`, `Stack.adapt_command`).
6. Teardown removes the agent containers and volumes (by label), the Compose project with its
   volumes and networks, and the runner, central and agent images, also on failure; `./dev` repeats it as a safety
   net on exit or interrupt.

TOTP codes are computed in the tests (RFC 6238). The central accepts one step before and after
the current one and never a step already used, so the helpers wait for a fresh step when needed.

## What is checked

API test (`run.py api`): setup through the API; sign-in with password + TOTP; enrolment with the
shown command (agent without Linux capabilities), node connected with versions and Docker
reachable; the agent port refuses forged identities (no client certificate with forged
`X-Ferryway-*` headers -> 403, `/repo/*` -> 403, direct requests to the app's 8081 from another
container -> 403, the `agent-endpoint` network alias unreachable from outside it, a forged
`X-Ferryway-Client-Ip` replaced by the real address in the audit log); the same token again is
refused (agent idle, failure audited, no second node); revocation reaches the agent within 2 s
and a restarted revoked agent is refused; with a 120 s certificate lifetime the agent renews at
two thirds of it and stays connected; Caddy stopped and started after the first certificate
expired, the agent reconnects with the renewed certificate; a second renewal follows; one-time
secrets never appear in the logs of the app, Caddy and the agents.

Browser test (`run.py ui`): setup wizard, sign-in, Users and Audit pages, "Add node" with step-up,
the shown command run as a real agent, the node connected in the dialog and the list, the
interface switched to Italian, revoke and delete through the dialogs (removal command shown
after both).
Browser errors and 5xx answers fail the test.
