"""What an administrator sees of a saved definition: its parts as text, masked
(:mod:`.masking`) or in clear (step-up), the unified diff between two versions (masked) and
the download archive (clear, step-up)."""

import difflib
import io
import json
import zipfile
from dataclasses import dataclass
from typing import Any

from ferryway_central.definitions.bundle import file_content
from ferryway_central.definitions.masking import Masker

CONTEXT_LINES = 3


@dataclass(frozen=True)
class Part:
    name: str
    """File path, or ``portainer/...`` / ``docker`` for the other parts."""
    role: str
    content: str


def _decode(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


def _one_line(name: str) -> str:
    return name.replace("\r", " ").replace("\n", " ")


def _pretty(value: Any) -> str:
    return json.dumps(value, sort_keys=True, indent=2, ensure_ascii=False)


def parts(bundle: dict[str, Any], masker: Masker | None) -> list[Part]:
    """The parts of ``bundle``; masked when ``masker`` is given, else in clear."""
    out: list[Part] = []
    compose = bundle.get("compose")
    if isinstance(compose, dict):
        for entry in compose.get("files") or []:
            role = str(entry.get("role", ""))
            text = _decode(file_content(entry))
            if masker is not None:
                text = masker.compose(text) if role == "compose" else masker.env(text)
            out.append(Part(str(entry.get("path", "")), role, text))
    portainer = bundle.get("portainer")
    if isinstance(portainer, dict):
        entry_point = str(portainer.get("entry_point") or "docker-compose.yml")
        file_text = str(portainer.get("file") or "")
        pairs = [
            (str(e.get("name", "")), str(e.get("value", "")))
            for e in portainer.get("env") or []
            if isinstance(e, dict)
        ]
        meta = {k: v for k, v in portainer.items() if k not in ("file", "env")}
        if masker is not None:
            file_text = masker.compose(file_text)
            # Each pair masked as a whole: a value may hold newlines (a pasted key), which
            # re-parsing joined "name=value" lines would split.
            env_text = "\n".join(f"{_one_line(n)}={masker.tag(n, v)}" for n, v in pairs)
        else:
            env_text = "\n".join(f"{n}={v}" for n, v in pairs)
        out.append(Part(f"portainer/{entry_point}", "portainer_compose", file_text))
        out.append(Part("portainer/stack.env", "portainer_env", env_text))
        out.append(Part("portainer/stack.json", "portainer_stack", _pretty(meta)))
    docker = bundle.get("docker")
    if docker is not None:
        shown = masker.docker(docker) if masker is not None else docker
        out.append(Part("docker", "docker", _pretty(shown)))
    return out


def diff(old: list[Part], new: list[Part], old_label: str, new_label: str) -> list[dict[str, str]]:
    """Unified diff (3 lines of context) per part name; empty text when unchanged."""
    before = {p.name: p.content for p in old}
    after = {p.name: p.content for p in new}
    names = [p.name for p in old] + [p.name for p in new if p.name not in before]
    out = []
    for name in names:
        lines = difflib.unified_diff(
            before.get(name, "").splitlines(),
            after.get(name, "").splitlines(),
            fromfile=f"{old_label}/{name}",
            tofile=f"{new_label}/{name}",
            n=CONTEXT_LINES,
            lineterm="",
        )
        out.append({"name": name, "diff": "\n".join(lines)})
    return out


def archive(bundle: dict[str, Any]) -> bytes:
    """Zip of the files (``compose/<host path>``), the Portainer parts and the Docker
    description, in clear."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        compose = bundle.get("compose")
        if isinstance(compose, dict):
            for entry in compose.get("files") or []:
                segments = [
                    p for p in str(entry.get("path", "")).split("/") if p not in ("", ".", "..")
                ]
                zf.writestr("compose/" + ("/".join(segments) or "file"), file_content(entry))
        portainer = bundle.get("portainer")
        if isinstance(portainer, dict):
            for part in parts({"portainer": portainer}, None):
                zf.writestr(part.name, part.content)
        if bundle.get("docker") is not None:
            zf.writestr("docker-description.json", _pretty(bundle["docker"]))
    return buf.getvalue()
