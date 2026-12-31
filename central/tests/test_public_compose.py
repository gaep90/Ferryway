"""The compose file of the repository root: one file, published images, nothing to set. It holds
the proxy configuration inline, which must stay the one the tests run."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _lines(text: str) -> list[str]:
    lines = (line.strip() for line in text.splitlines())
    return [line for line in lines if line and not line.startswith("#")]


def test_the_inline_proxy_configuration_is_the_tested_one() -> None:
    compose = (ROOT / "compose.yaml").read_text()
    found = re.search(r"^ +CADDYFILE: \|\n((?: {8}.*\n|\n)+)", compose, re.MULTILINE)
    assert found is not None
    inline = found[1].replace("$$", "$")
    assert _lines(inline) == _lines((ROOT / "deploy/central/Caddyfile").read_text())


def test_same_versions_as_the_rest_of_the_repository() -> None:
    compose = (ROOT / "compose.yaml").read_text()
    caddy = re.compile(r"image: (caddy:\S+)")
    assert caddy.findall(compose) == caddy.findall(
        (ROOT / "deploy/central/compose.yaml").read_text()
    )
    released = re.search(r"^## (\d+\.\d+\.\d+)$", (ROOT / "CHANGELOG.md").read_text(), re.M)
    assert released is not None
    assert f"ferryway-central:{released[1]}" in compose
