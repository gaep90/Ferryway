"""The check of Portainer's configuration archives (PB8): what counts as a good copy."""

import os
from pathlib import Path

import pytest

from ferryway_central.portainer import archive
from tests import portainer_archives as made

PASSWORD = "test-only-archive-password"  # noqa: S105


def refused(tmp_path: Path, content: bytes, password: str = PASSWORD) -> str:
    path = tmp_path / "archive"
    path.write_bytes(content)
    with pytest.raises(archive.ArchiveError) as err:
        archive.check(path, password)
    return err.value.code


BIG = {**made.FILES, "compose/9/random.bin": os.urandom(3 * made.BLOCK)}


@pytest.mark.parametrize(
    "files",
    [
        made.FILES,
        BIG,  # several encrypted blocks
        {f"./{k}": v for k, v in made.FILES.items()},
        {"portainer.edb": b"x", "portainer.key": b"x"},
    ],
    ids=["small", "blocks", "dot-names", "encrypted-database"],
)
def test_a_whole_archive_passes(tmp_path: Path, files: dict[str, bytes]) -> None:
    path = tmp_path / "archive"
    path.write_bytes(made.archive(PASSWORD, files))
    archive.check(path, PASSWORD)
    assert [p.name for p in tmp_path.iterdir()] == ["archive"]  # nothing unpacked


@pytest.mark.parametrize(
    "files",
    [
        {k: v for k, v in made.FILES.items() if k != "portainer.db"},  # Portainer's own race
        {**made.FILES, "portainer.db": b""},
        {k: v for k, v in made.FILES.items() if k != "portainer.key"},
        {"portainer.key": b"x", "backup/portainer.db": b"x"},  # not at the top
        {},
    ],
    ids=["no-database", "empty-database", "no-key", "database-elsewhere", "empty"],
)
def test_an_archive_without_its_database_or_key_is_incomplete(
    tmp_path: Path, files: dict[str, bytes]
) -> None:
    assert refused(tmp_path, made.archive(PASSWORD, files)) == "archive_incomplete"


def test_a_cut_or_foreign_archive_is_incomplete(tmp_path: Path) -> None:
    whole = made.archive(PASSWORD, BIG)
    between_blocks = 38 + 2 * (made.BLOCK + 16)
    for cut in (0, 10, 20, 38, 1000, between_blocks, len(whole) - 7):
        assert refused(tmp_path, whole[:cut]) == "archive_incomplete", cut
    assert refused(tmp_path, whole, "another") == "archive_incomplete"


def test_another_header_says_nothing_about_the_content(tmp_path: Path) -> None:
    clear = made.tar_gz(made.FILES)
    fips = made.encrypt(clear, PASSWORD, b"FIPS-AES256-GCM")
    assert refused(tmp_path, fips) == "archive_unknown_format"
    assert refused(tmp_path, b"<html>sign in</html>") == "archive_unknown_format"
    path = tmp_path / "clear"
    path.write_bytes(clear)
    with pytest.raises(archive.ClearArchiveError):
        archive.check(path, PASSWORD)
