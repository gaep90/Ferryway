# Runner of the end-to-end tests (./dev e2e, ./dev e2e-ui): a base image with Python 3.12+
# plus the Docker CLI and the Compose plugin, which drive the host's Docker Engine through the
# mounted socket. ./dev passes the base image: python:3.13-slim for the API test, the official
# Playwright image (same version as @playwright/test in web/package.json) for the browser test.
# The docker:<version>-cli image ships static binaries, so they run on any base.
ARG BASE_IMAGE=python:3.13-slim
ARG DOCKER_CLI_IMAGE=docker:29.10.0-cli

FROM ${DOCKER_CLI_IMAGE} AS docker

FROM ${BASE_IMAGE}
COPY --from=docker /usr/local/bin/docker /usr/local/bin/docker
COPY --from=docker /usr/local/libexec/docker/cli-plugins/docker-compose /usr/local/libexec/docker/cli-plugins/docker-compose
# The Git server of the migration test (gitserver.py); the Playwright image has git.
RUN command -v git >/dev/null || (apt-get update -qq \
  && apt-get install -y -qq --no-install-recommends git >/dev/null && rm -rf /var/lib/apt/lists/*)
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
