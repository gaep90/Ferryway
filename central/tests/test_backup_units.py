"""Units of the backup: manifest counting rules (B4), restic wrapper (exit codes, secrets kept
out of errors and arguments), result mapping, time parsing. Invented values only."""

import stat
from pathlib import Path

import pytest

from ferryway_central.backup import manifest
from ferryway_central.backup import model as m
from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb
from ferryway_central.restic import ResticError, ResticProcess, safe_error

PASSWORD = "test-only-repo-pass-7"  # noqa: S105 - fake test value


def node(path: str, kind: str, size: int = 0) -> dict[str, object]:
    return {"struct_type": "node", "path": path, "type": kind, "size": size}


def test_count_items_rules() -> None:
    nodes = [
        node("/data", "dir"),
        node("/data/binds", "dir"),
        node("/data/binds/srv", "dir"),
        node("/data/binds/srv/app", "dir"),  # mount point: not counted
        node("/data/binds/srv/app/a.txt", "file", 5),
        node("/data/binds/srv/app/hard-a.txt", "file", 5),  # hard link: once per path
        node("/data/binds/srv/app/cache", "dir"),  # mount point of the nested bind
        node("/data/binds/srv/app/cache/x", "file", 3),
        node("/data/binds/etc/app.conf", "file", 11),  # single-file bind
        node("/data/volumes/v1", "dir"),
        node("/data/volumes/v1/sock", "socket"),
        node("/data/volumes/v1/dev", "chardev"),
        node("/data/volumes/v1/link", "symlink"),
        node("/data/volumes/v1/sub", "dir"),
    ]
    items = {
        i.name: i
        for i in manifest.count_items(
            ["v1"], ["/srv/app", "/srv/app/cache", "/etc/app.conf"], nodes
        )
    }
    app = items["/srv/app"]
    assert (app.regular_files, app.regular_file_bytes, app.dirs) == (2, 10, 0)
    cache = items["/srv/app/cache"]
    assert (cache.regular_files, cache.regular_file_bytes, cache.dirs) == (1, 3, 0)
    conf = items["/etc/app.conf"]
    assert (conf.regular_files, conf.regular_file_bytes) == (1, 11)
    v1 = items["v1"]
    assert (v1.dirs, v1.symlinks, v1.other_nodes) == (1, 1, 2)
    assert v1.path_in_snapshot == "/data/volumes/v1"
    assert conf.path_in_snapshot == "/data/binds/etc/app.conf"


def test_failure_and_outcome_mapping() -> None:
    assert m.failure_code(pb.BACKUP_FAILURE_RESTART_UNHEALTHY) == "restart_unhealthy"
    assert m.failure_code(pb.BACKUP_FAILURE_PREFLIGHT_LOCKED) == "preflight_locked"
    assert m.failure_code(999) == "unknown"
    assert m.outcome_state(pb.OPERATION_OUTCOME_TIMED_OUT) == "failed"
    assert m.outcome_state(pb.OPERATION_OUTCOME_CANCELLED) == "cancelled"
    assert m.outcome_state(0) == "failed"
    assert m.display_state("pending") == "waiting"


def test_parse_time() -> None:
    at = m.parse_time("2026-12-10T10:00:02.623456789Z")
    assert at is not None and at.microsecond == 623456 and at.utcoffset() is not None
    assert m.parse_time("2026-12-10T10:00:02+01:00") is not None
    assert m.parse_time("") is None and m.parse_time("garbage") is None


def test_safe_error_drops_secret_lines() -> None:
    stderr = (
        b"Fatal: wrong password or no key found\n"
        + f'{{"message_type":"exit_error","code":12,"message":"key {PASSWORD} bad"}}\n'.encode()
    )
    assert safe_error(stderr, [PASSWORD]) == "Fatal: wrong password or no key found"
    assert safe_error(b"", [PASSWORD]) == ""


def _script(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "fake-restic"
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


async def test_restic_process_exit_codes_and_secrets(tmp_path: Path) -> None:
    args_file = tmp_path / "args"
    script = _script(
        tmp_path,
        f'echo "$@" > {args_file}\n'
        f'[ "$RESTIC_PASSWORD" = "{PASSWORD}" ] || exit 99\n'
        'case "$3" in\n'
        '  snapshots) echo \'[{"id":"abc","tags":["fw-kind=meta"]}]\' ;;\n'
        '  unlock) echo "Fatal: wrong password $RESTIC_PASSWORD" >&2;\n'
        '    echo "Fatal: bad" >&2; exit 12 ;;\n'
        '  backup) echo \'{"message_type":"status"}\'; '
        'echo \'{"message_type":"summary","snapshot_id":"def"}\' ;;\n'
        '  ls) echo \'{"struct_type":"snapshot"}\';\n'
        '    echo \'{"struct_type":"node","path":"/x"}\' ;;\n'
        "esac\n",
    )
    restic = ResticProcess("rclone:DEST:root/repos/r1", {"RESTIC_PASSWORD": PASSWORD}, str(script))
    assert await restic.snapshots(["fw-kind=meta"]) == [{"id": "abc", "tags": ["fw-kind=meta"]}]
    assert PASSWORD not in args_file.read_text()
    assert (await restic.backup(tmp_path, host="h", tags=["a=b"], parent=None))[
        "snapshot_id"
    ] == "def"
    assert await restic.ls("def") == [{"struct_type": "node", "path": "/x"}]
    with pytest.raises(ResticError) as err:
        await restic.unlock_remove_all()
    assert err.value.code == "wrong_password" and err.value.exit_code == 12
    assert PASSWORD not in str(err.value) and str(err.value) == "Fatal: bad"
    missing = ResticProcess("r", {"RESTIC_PASSWORD": PASSWORD}, str(tmp_path / "none"))
    with pytest.raises(ResticError) as err:
        await missing.snapshots([])
    assert err.value.code == "not_found"


async def test_restic_exit_3_only_for_backup(tmp_path: Path) -> None:
    """Exit 3 ("incomplete snapshot") is a backup result only: any other command fails, and
    an incomplete metadata tree is removed and fails the attempt (never adopted later)."""
    args_file = tmp_path / "args"
    script = _script(
        tmp_path,
        f'echo "$@" >> {args_file}\n'
        'case "$3" in\n'
        '  backup) echo \'{"message_type":"summary","snapshot_id":"inc"}\'; exit 3 ;;\n'
        "  forget) exit 0 ;;\n"
        "  *) echo 'partial' >&2; exit 3 ;;\n"
        "esac\n",
    )
    restic = ResticProcess("r", {"RESTIC_PASSWORD": PASSWORD}, str(script))
    with pytest.raises(ResticError) as err:
        await restic.snapshots([])
    assert err.value.exit_code == 3
    with pytest.raises(ResticError) as err:
        await restic.backup(tmp_path, host="h", tags=["a=b"], parent=None)
    assert err.value.code == "incomplete"
    assert "-r r forget inc" in args_file.read_text()
