"""Version and agent image a published central is built with (docs/dev/publishing-images.md)."""

import os
import subprocess
import sys

import pytest

SHOW = (
    "from ferryway_central import __version__, settings_store as s;"
    "print(__version__, s.AGENT_IMAGE.default)"
)


@pytest.mark.parametrize(
    ("env", "shown"),
    [
        ({}, "0.0.0 ferryway-agent:dev"),
        ({"FERRYWAY_VERSION": "", "FERRYWAY_AGENT_IMAGE": ""}, "0.0.0 ferryway-agent:dev"),
        (
            {
                "FERRYWAY_VERSION": "1.2.3",
                "FERRYWAY_AGENT_IMAGE": "registry.example.test/ferryway-agent:1.2.3",
            },
            "1.2.3 registry.example.test/ferryway-agent:1.2.3",
        ),
    ],
)
def test_the_image_says_its_version_and_its_agent(env: dict[str, str], shown: str) -> None:
    base = {k: v for k, v in os.environ.items() if not k.startswith("FERRYWAY_")}
    out = subprocess.run(  # noqa: S603 - this interpreter, fixed code
        [sys.executable, "-c", SHOW],
        env={**base, **env},
        capture_output=True,
        text=True,
        check=True,
    )
    assert out.stdout.strip() == shown
