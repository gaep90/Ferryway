"""Fixed list of system bind paths (specification, "Agente", bind folders). The agent applies
it and reports ``system_path``; the central mirrors it to lock such binds even when an agent
did not flag them, and to explain the reason."""

import posixpath

PREFIXES = ("/proc", "/sys", "/dev", "/run")
"""The path or anything below it (``/run`` covers the Docker socket)."""
EXACT = (
    "/",
    "/etc/localtime",
    "/etc/timezone",
    "/etc/hosts",
    "/etc/hostname",
    "/etc/resolv.conf",
)
DEFAULT_DOCKER_ROOT = "/var/lib/docker"


def clean(path: str) -> str:
    """``filepath.Clean`` equivalent for absolute paths; ``/var/run`` is read as ``/run``."""
    cleaned = posixpath.normpath(path)
    if cleaned.startswith("//"):
        cleaned = "/" + cleaned.lstrip("/")
    if cleaned == "/var/run" or cleaned.startswith("/var/run/"):
        cleaned = "/run" + cleaned[len("/var/run") :]
    return cleaned


def _below(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


def system_reason(path: str, docker_root_dir: str | None = None) -> str | None:
    """The list entry that ``path`` matches, or None."""
    cleaned = clean(path)
    if cleaned in EXACT:
        return cleaned
    for prefix in PREFIXES:
        if _below(cleaned, prefix):
            return prefix
    root = clean(docker_root_dir) if docker_root_dir else DEFAULT_DOCKER_ROOT
    if root != "/" and _below(cleaned, root):
        return root
    return None
