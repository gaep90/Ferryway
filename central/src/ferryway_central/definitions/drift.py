"""Drift decision table (stage 4 design, "Read definition", step 5; K2, K8). The agent decides
and reports the drift; the central applies the same table when an answer carries
``DEFINITION_DRIFT_UNSPECIFIED`` (and the tests pin it). The first matching row wins:

1. standalone container, or Compose files not read -> ``not_applicable``
2. a ``config_files`` entry is missing -> ``moved`` (K2: enough to detect a move)
3. helper failed, no service, or a service without ``current_hash`` or (deployed services
   only) without deployed Compose version -> ``unknown``
4. a deployed service whose hash differs was deployed by another Compose major version than
   the helper's -> ``unknown`` with warning ``compose_version_differs`` (K8: Compose 5.8.0 does
   not reproduce the hash of an unchanged service with a relative bind deployed by 2.35.0)
5. a hash differs, or a service is in the files with no container (``not_deployed``) ->
   ``newer`` (warning ``compose_version_differs`` when a differing service was deployed by
   another version of the helper's major version)
6. otherwise -> ``none``

Versions are compared without a leading ``v``. This is the agent's table
(``agent/internal/definition/drift.go``); the tests pin the same cases.

File modification times are never used (K2: false positives on ``touch`` and comments).
"""

from dataclasses import dataclass

from ferryway_central.db.models import DefinitionDrift


@dataclass(frozen=True)
class ServiceHash:
    service: str
    label_hash: str
    current_hash: str
    deployed_compose_version: str
    not_deployed: bool = False


def _norm(version: str) -> str:
    version = version.strip()
    return version[1:] if version.startswith("v") else version


def _major(version: str) -> str:
    return _norm(version).split(".", 1)[0]


def decide(
    *,
    single_container: bool,
    read_compose_files: bool,
    missing_config_files: bool,
    helper_failed: bool,
    services: list[ServiceHash],
    helper_compose_version: str,
) -> tuple[DefinitionDrift, list[str]]:
    if single_container or not read_compose_files:
        return DefinitionDrift.NOT_APPLICABLE, []
    if missing_config_files:
        return DefinitionDrift.MOVED, []
    if (
        helper_failed
        or not services
        or any(
            not s.current_hash or (not s.deployed_compose_version and not s.not_deployed)
            for s in services
        )
    ):
        return DefinitionDrift.UNKNOWN, []
    differing = [s for s in services if not s.not_deployed and s.current_hash != s.label_hash]
    helper_major = _major(helper_compose_version)
    if any(_major(s.deployed_compose_version) != helper_major for s in differing):
        return DefinitionDrift.UNKNOWN, ["compose_version_differs"]
    if differing or any(s.not_deployed for s in services):
        helper = _norm(helper_compose_version)
        warnings = (
            ["compose_version_differs"]
            if any(_norm(s.deployed_compose_version) != helper for s in differing)
            else []
        )
        return DefinitionDrift.NEWER, warnings
    return DefinitionDrift.NONE, []
