"""HTTP API under ``/api/v1``: :data:`router` includes every sub-router."""

from fastapi import APIRouter

from ferryway_central.api import alerts as alerts_api
from ferryway_central.api import (
    api_tokens,
    audit,
    auth,
    backups,
    browse,
    destinations,
    maintenance,
    migrations,
    node_settings,
    nodes,
    oidc,
    operations,
    overview,
    portainer,
    portainer_backups,
    restore_tests,
    schedules,
    seconds,
    setup,
    stacks,
    telemetry,
    users,
)
from ferryway_central.api import recovery as recovery_api
from ferryway_central.api import restores as restores_api

router = APIRouter(prefix="/api/v1")
router.include_router(setup.router)
router.include_router(auth.router)
router.include_router(oidc.router)
router.include_router(users.router)
router.include_router(telemetry.router)
router.include_router(api_tokens.router)
router.include_router(audit.router)
router.include_router(nodes.router)
router.include_router(node_settings.router)
router.include_router(stacks.router)
router.include_router(portainer.router)
router.include_router(portainer_backups.router)
router.include_router(portainer_backups.removed_router)
router.include_router(destinations.router)
router.include_router(operations.router)
router.include_router(backups.router)
router.include_router(recovery_api.router)
router.include_router(alerts_api.router)
router.include_router(schedules.router)
router.include_router(maintenance.router)
router.include_router(restores_api.router)
router.include_router(migrations.router)
router.include_router(restore_tests.router)
router.include_router(seconds.router)
router.include_router(browse.router)
router.include_router(overview.router)
