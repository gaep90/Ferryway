"""Definitions: masking (planted values absent from masked text), bundle and versions (a version
only when the HMAC changes), drift table, diff and archive."""

import io
import json
import zipfile

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central.db.models import DefinitionVersion, Node, Stack
from ferryway_central.definitions import bundle as bundles
from ferryway_central.definitions import drift, views
from ferryway_central.definitions.masking import Masker
from ferryway_central.security.keys import KeySet
from tests import secrets_fixtures as sx

KEYS = KeySet(bytes(range(32)))


def masker(stack: str = "stack-1") -> Masker:
    return Masker(KEYS.definition_hmac, stack)


def test_env_masking_hides_every_value_and_keeps_names() -> None:
    out = masker().env(sx.DOTENV)
    assert sx.DOTENV_SECRET not in out
    assert "DB_PASSWORD=«hidden:" in out
    assert "# invented values" in out
    assert "multi" not in out  # multi-line quoted value hidden whole


def test_equal_values_get_equal_tags_per_stack() -> None:
    a = masker().env("A=one\nB=one\nC=two")
    lines = a.split("\n")
    assert lines[0].split("=")[1] != lines[1].split("=")[1]  # name is part of the tag
    assert masker().env("A=one") == masker().env("A=one")
    assert masker("stack-2").env("A=one") != masker().env("A=one")


def test_compose_masking() -> None:
    out = masker().compose(sx.COMPOSE)
    for secret in (
        sx.INLINE_SECRET,
        sx.FLAG_SECRET,
        sx.URL_SECRET,
        sx.LABEL_SECRET,
        sx.DRIVER_OPTS_SECRET,
        sx.EXEC_FLAG_SECRET,
        sx.FLOW_LABEL_SECRET,
        sx.URL_TOKEN_SECRET,
        sx.HEALTHCHECK_SECRET,
    ):
        assert secret not in out, secret
    assert out.count("\n") == sx.COMPOSE.count("\n")  # lines kept: the diff stays readable
    assert "APP_DB_PASS: «hidden:" in out
    assert "image: registry.example.test/team/web:2.1" in out
    assert "- ./data:/data" in out
    assert "--verbose" in out


@pytest.mark.parametrize(
    "text",
    [
        "services:\n  a:\n    environment: {SECRET_X: hidden-value-1, B: hidden-value-2}\n",
        "services:\n  a:\n    environment: [\n      'X=hidden-value-1',\n"
        "      'Y=hidden-value-2'\n    ]\n",
        "services:\n  a:\n    secrets_conf:\n      inner: hidden-value-1\n"
        "      other: hidden-value-2\n",
        "services:\n  a:\n    api_key: |\n      hidden-value-1\n      hidden-value-2\n",
        'x-env: &env\n  environment:\n    A: hidden-value-1\n    B: "hidden-value-2"\n',
        "\tbroken: yaml\nkey = hidden-value-1\npassword: hidden-value-2\n",
        "services:\n  a:\n    command: run --auth-token hidden-value-1 --api-key=hidden-value-2\n",
        # Flow (exec) form: the item after a sensitive flag, single and multi-line.
        'services:\n  a:\n    command: ["redis-server", "--requirepass", "hidden-value-1"]\n'
        "    entrypoint: [app, --api-key, hidden-value-2]\n",
        "services:\n  a:\n    command: [\n      app, --token,\n      'hidden-value-1',\n"
        '      "--password", "hidden-value-2"\n    ]\n',
        'services:\n  a:\n    healthcheck:\n      test: ["CMD", "probe", "--pass", '
        '"hidden-value-1"]\n    command: [app, "--key=hidden-value-2"]\n',
        # Flow-style labels with a sensitive key.
        'services:\n  a:\n    labels: ["auth.password=hidden-value-1", "x.token=hidden-value-2"]\n',
        "services:\n  a:\n    labels: {auth.password: hidden-value-1, 'x.secret': "
        '"hidden-value-2", name: a}\n',
        "services:\n  a:\n    x-conf: {nested: {api_key: [hidden-value-1]}, "
        "env: [A_TOKEN=hidden-value-2]}\n",
        # URL user-info: a token alone as the user name.
        "services:\n  a:\n    build:\n      context: https://hidden-value-1@git.example.test/r.git\n"
        "    labels: [src=https://u:hidden-value-2@git.example.test/r.git]\n",
    ],
)
def test_compose_masking_edge_cases(text: str) -> None:
    out = masker().compose(text)
    assert "hidden-value-1" not in out
    assert "hidden-value-2" not in out


def test_compose_flow_masking_keeps_structure() -> None:
    text = (
        "services:\n  a:\n"
        '    command: ["redis-server", "--requirepass", "planted-1", "--port", "6379"]\n'
        "    labels: {example.auth.password: planted-2, example.name: a}\n"
        "    entrypoint: [\n      app,\n      --token, planted-3,  # comment\n      run\n    ]\n"
    )
    out = masker().compose(text)
    assert "planted" not in out
    assert out.count("\n") == text.count("\n")
    assert '"--requirepass", «hidden:' in out
    assert '"--port", "6379"]' in out
    assert "example.name: a}" in out
    assert "# comment" in out and "      run" in out


def test_url_userinfo_token_masked() -> None:
    m = masker()
    out = m.text("https://planted-token@git.example.test/r.git and ssh://git@h/x")
    assert "planted-token" not in out and "@git.example.test/r.git" in out
    assert m.text("https://example.test/a@b") == "https://example.test/a@b"
    out = m.text("https://user:planted#pw?x@db.example.test/app")
    assert "planted" not in out and out.startswith("https://user:«hidden:")


def test_unclosed_flow_falls_back_to_line_masking() -> None:
    text = "services:\n  a:\n    command: [app,\n    environment:\n      - NAME=planted-1\n"
    out = masker().compose(text)
    assert "planted-1" not in out


def test_docker_description_masking() -> None:
    desc = {
        "containers": [
            {
                "Name": "tool",
                "Config": {
                    "Env": [f"API_TOKEN={sx.INLINE_SECRET}", "PATH=/usr/bin"],
                    "Cmd": [
                        "serve",
                        "--password",
                        sx.FLAG_SECRET,
                        f"--db=postgres://u:{sx.URL_SECRET}@h/db",
                    ],
                    "Labels": {
                        "example.auth": sx.LABEL_SECRET,
                        "example.name": "tool",
                        "example.source": f"https://{sx.URL_TOKEN_SECRET}@git.example.test/r",
                    },
                    "Healthcheck": {
                        "Test": ["CMD", "mysqladmin", "--password", sx.HEALTHCHECK_SECRET]
                    },
                },
                "HostConfig": {
                    "LogConfig": {"Config": {"splunk-token": sx.INLINE_SECRET}},
                    "Mounts": [sx.VOLUME_MOUNT],
                },
            }
        ],
        "volumes": [
            {
                "Name": "share",
                "Driver": "local",
                "Options": {"type": "cifs", "o": f"username=u,password={sx.CIFS_SECRET}"},
            }
        ],
        "networks": [],
    }
    out = json.dumps(masker().docker(desc), ensure_ascii=False)
    for secret in (
        sx.INLINE_SECRET,
        sx.FLAG_SECRET,
        sx.URL_SECRET,
        sx.LABEL_SECRET,
        sx.CIFS_SECRET,
        sx.MOUNT_OPT_SECRET,
        sx.URL_TOKEN_SECRET,
        sx.HEALTHCHECK_SECRET,
    ):
        assert secret not in out, secret
    assert "PATH=«hidden:" in out  # every Env value is hidden
    assert '"example.name": "tool"' in out


def test_portainer_env_masked_per_pair() -> None:
    bundle = {
        "portainer": {
            "file": "services: {}\n",
            "env": [
                {"name": "APP_KEY", "value": sx.PORTAINER_PEM_VALUE},
                {"name": "MODE", "value": "prod"},
            ],
        }
    }
    masked = {p.name: p.content for p in views.parts(bundle, masker())}
    env = masked["portainer/stack.env"]
    assert sx.PEM_SECRET not in env
    assert env.count("\n") == 1 and env.startswith("APP_KEY=«hidden:")
    clear = {p.name: p.content for p in views.parts(bundle, None)}
    assert sx.PEM_SECRET in clear["portainer/stack.env"]


# --- drift table ---------------------------------------------------------------------------------

S = drift.ServiceHash


def _decide(services: list[drift.ServiceHash], **kw: object) -> tuple[str, list[str]]:
    args: dict[str, object] = {
        "single_container": False,
        "read_compose_files": True,
        "missing_config_files": False,
        "helper_failed": False,
        "helper_compose_version": "5.8.0",
    }
    args.update(kw)
    d, w = drift.decide(services=services, **args)  # type: ignore[arg-type]
    return d.value, w


def test_drift_table() -> None:
    same = [S("app", "h", "h", "5.8.0")]
    assert _decide(same, single_container=True) == ("not_applicable", [])
    assert _decide(same, read_compose_files=False) == ("not_applicable", [])
    assert _decide(same, missing_config_files=True) == ("moved", [])
    assert _decide(same, helper_failed=True) == ("unknown", [])
    assert _decide([S("app", "h", "", "5.8.0")]) == ("unknown", [])
    assert _decide([S("app", "h", "h", "")]) == ("unknown", [])
    assert _decide(same) == ("none", [])
    assert _decide([S("app", "h", "x", "5.8.0")]) == ("newer", [])
    assert _decide([S("app", "h", "x", "5.7.1")]) == ("newer", ["compose_version_differs"])


@pytest.mark.parametrize(
    ("services", "helper", "expected"),
    [
        # Same cases as agent/internal/definition/drift.go (TestDriftTable).
        ([], "5.8.0", ("unknown", [])),
        (
            [S("a", "h", "x", "2.35.0"), S("b", "h", "x", "5.8.0")],
            "5.8.0",
            ("unknown", ["compose_version_differs"]),
        ),
        ([S("a", "h", "h", "2.35.0")], "5.8.0", ("none", [])),
        # Row 4 looks at the differing services only.
        ([S("a", "h", "h", "2.35.0"), S("b", "h", "x", "5.8.0")], "5.8.0", ("newer", [])),
        ([S("a", "h", "x", "5.7.1")], "v5.8.0", ("newer", ["compose_version_differs"])),
        ([S("a", "h", "x", "v5.8.0")], "5.8.0", ("newer", [])),
        # A service in the files with no container.
        ([S("a", "h", "h", "5.8.0"), S("b", "", "x", "", True)], "5.8.0", ("newer", [])),
        ([S("a", "h", "h", "2.35.0"), S("b", "", "x", "", True)], "5.8.0", ("newer", [])),
        ([S("b", "", "", "", True)], "5.8.0", ("unknown", [])),
    ],
)
def test_drift_table_matches_agent(
    services: list[drift.ServiceHash], helper: str, expected: tuple[str, list[str]]
) -> None:
    assert _decide(services, helper_compose_version=helper) == expected


def test_drift_row_4_compose_major_version() -> None:
    # K8: a Compose 2.35.0 deployment whose hash 5.8.0 does not reproduce proves nothing.
    assert _decide([S("web", "h", "x", "2.35.0"), S("app", "a", "a", "2.35.0")]) == (
        "unknown",
        ["compose_version_differs"],
    )
    # Equal hashes still give "none".
    assert _decide([S("app", "a", "a", "2.35.0")]) == ("none", [])


# --- bundle and versions --------------------------------------------------------------


async def test_version_only_when_hmac_changes(session: AsyncSession) -> None:
    node = Node(name="node-example", status="active")
    session.add(node)
    await session.flush()
    stack = Stack(node_id=node.id, key="container:tool", kind="container", name="tool")
    session.add(stack)
    await session.flush()
    first = bundles.make(None, None, {"containers": [{"Name": "tool"}]})
    kw = {
        "source": "docker",
        "drift": "not_applicable",
        "compose_version": "",
        "operation_id": None,
    }
    saved = await bundles.save(session, KEYS, stack, first, now=stack.created_at, **kw)  # type: ignore[arg-type]
    assert saved is not None and saved.created and saved.row.version == 1
    again = await bundles.save(
        session, KEYS, stack, json.loads(json.dumps(first)), now=stack.created_at, **kw
    )  # type: ignore[arg-type]
    assert again is not None and not again.created and again.row.version == 1
    second = bundles.make(None, None, {"containers": [{"Name": "tool", "Image": "x"}]})
    changed = await bundles.save(session, KEYS, stack, second, now=stack.created_at, **kw)  # type: ignore[arg-type]
    assert changed is not None and changed.created and changed.row.version == 2
    await session.commit()
    row = await bundles.get_version(session, stack.id, 2)
    assert isinstance(row, DefinitionVersion)
    assert b"Image" not in row.content  # encrypted at rest
    assert bundles.decrypt(KEYS, row) == second


def _bundle(env_value: str) -> dict[str, object]:
    compose = {
        "working_dir": "/srv/example",
        "config_files": ["/srv/example/compose.yaml"],
        "environment_file": "",
        "missing_files": [],
        "files": [
            bundles.file_entry("/srv/example/compose.yaml", "compose", sx.COMPOSE.encode()),
            bundles.file_entry(
                "/srv/example/.env", "dotenv", f"DB_PASSWORD={env_value}\n".encode()
            ),
        ],
    }
    return bundles.make(compose, None, {"containers": []})


def test_diff_is_masked_and_shows_changed_lines() -> None:
    m = masker()
    old = views.parts(_bundle(sx.DOTENV_SECRET), m)
    new = views.parts(_bundle(sx.ENV_FILE_SECRET), m)
    out = views.diff(old, new, "v1", "v2")
    text = json.dumps(out)
    assert sx.DOTENV_SECRET not in text and sx.ENV_FILE_SECRET not in text
    by_name = {p["name"]: p["diff"] for p in out}
    assert by_name["/srv/example/compose.yaml"] == ""
    assert "-DB_PASSWORD=«hidden:" in by_name["/srv/example/.env"]
    assert "+DB_PASSWORD=«hidden:" in by_name["/srv/example/.env"]


def test_archive_holds_clear_files_with_safe_paths() -> None:
    b = _bundle(sx.DOTENV_SECRET)
    b["compose"]["files"].append(bundles.file_entry("/../../etc/evil", "dotenv", b"x"))  # type: ignore[index]
    with zipfile.ZipFile(io.BytesIO(views.archive(b))) as zf:
        names = zf.namelist()
        assert "compose/srv/example/.env" in names
        assert "compose/etc/evil" in names
        assert all(".." not in n for n in names)
        assert sx.DOTENV_SECRET.encode() in zf.read("compose/srv/example/.env")
        assert "docker-description.json" in names
