"""Invented secrets planted in definitions for masking and leak tests (test values only)."""

DOTENV_SECRET = "test-only-dotenv-value-7Q"  # noqa: S105
ENV_FILE_SECRET = "test-only-envfile-value-3K"  # noqa: S105
INLINE_SECRET = "test-only-inline-value-9Z"  # noqa: S105
FLAG_SECRET = "test-only-flag-value-5M"  # noqa: S105
PORTAINER_ENV_SECRET = "test-only-portainer-env-2P"  # noqa: S105
CIFS_SECRET = "test-only-cifs-value-8C"  # noqa: S105
URL_SECRET = "test-only-url-value-4U"  # noqa: S105
LABEL_SECRET = "test-only-label-value-6L"  # noqa: S105
PORTAINER_KEY = "ptr_test-only-portainer-key-1A"
GIT_SECRET = "test-only-git-value-0G"  # noqa: S105
MOUNT_OPT_SECRET = "test-only-mount-opt-value-1V"  # noqa: S105
DRIVER_OPTS_SECRET = "test-only-driver-opts-value-2D"  # noqa: S105
PEM_SECRET = "test-only-pem-line-value-3P"  # noqa: S105
EXEC_FLAG_SECRET = "test-only-exec-flag-value-4E"  # noqa: S105
FLOW_LABEL_SECRET = "test-only-flow-label-value-5F"  # noqa: S105
URL_TOKEN_SECRET = "test-only-url-token-value-6T"  # noqa: S105
HEALTHCHECK_SECRET = "test-only-healthcheck-value-7H"  # noqa: S105
# A multi-line Portainer Env value (a pasted key): continuation lines look like a comment
# and like a NAME=value line, which line-based env masking would leave in clear.
PORTAINER_PEM_VALUE = f"-----BEGIN KEY-----\n# {PEM_SECRET}\nLEFT_{PEM_SECRET}=x\n-----END KEY-----"

ALL = (
    DOTENV_SECRET,
    ENV_FILE_SECRET,
    INLINE_SECRET,
    FLAG_SECRET,
    PORTAINER_ENV_SECRET,
    CIFS_SECRET,
    URL_SECRET,
    LABEL_SECRET,
    MOUNT_OPT_SECRET,
    DRIVER_OPTS_SECRET,
    PEM_SECRET,
    EXEC_FLAG_SECRET,
    FLOW_LABEL_SECRET,
    URL_TOKEN_SECRET,
    HEALTHCHECK_SECRET,
)

COMPOSE = f"""services:
  app:
    image: registry.example.test/team/web:2.1
    command: ["serve", "--password={FLAG_SECRET}", "--verbose",
              "--password", "{EXEC_FLAG_SECRET}"]
    build:
      context: https://{URL_TOKEN_SECRET}@git.example.test/team/web.git
    healthcheck:
      test: ["CMD", "probe", "--auth-token", "{HEALTHCHECK_SECRET}"]
    environment:
      APP_MODE: production
      APP_DB_PASS: {INLINE_SECRET}
    env_file:
      - ./app.env
    labels:
      - "traefik.http.middlewares.auth.basicauth.users=admin:{LABEL_SECRET}"
    volumes:
      - ./data:/data
  db:
    image: postgres:18-alpine
    environment:
      - POSTGRES_PASSWORD=${{DB_PASSWORD}}
      - DATABASE_URL=postgres://app:{URL_SECRET}@db.example.test/app
    entrypoint:
      - docker-entrypoint.sh
      - --token
      - {FLAG_SECRET}
    command: [
      postgres,
      --requirepass, {EXEC_FLAG_SECRET}
    ]
    labels: ["example.auth.password={FLOW_LABEL_SECRET}", "example.name=db"]
  cache:
    image: redis:8-alpine
    labels: {{example.api-key: "{FLOW_LABEL_SECRET}", example.name: cache}}
volumes:
  share:
    driver: local
    driver_opts:
      type: cifs
      o: "username=app,password={DRIVER_OPTS_SECRET}"
      device: //files.example.test/share
  inline:
    driver_opts: {{type: cifs, o: "password={DRIVER_OPTS_SECRET}"}}
"""

# HostConfig.Mounts of a standalone container started with
# docker run --mount type=volume,volume-driver=local,volume-opt=type=cifs,volume-opt=o=...
# (the Engine echoes the options there).
VOLUME_MOUNT = {
    "Type": "volume",
    "Source": "share",
    "Target": "/share",
    "VolumeOptions": {
        "DriverConfig": {
            "Name": "local",
            "Options": {"type": "cifs", "o": f"username=app,password={MOUNT_OPT_SECRET}"},
        }
    },
}

DOTENV = f"""# invented values
DB_PASSWORD={DOTENV_SECRET}
EMPTY=
QUOTED="multi
line {DOTENV_SECRET}"
"""

APP_ENV = f"APP_SECRET={ENV_FILE_SECRET}\nAPP_LEVEL=debug\n"
