"""HTTP API under ``/api/v1``: :data:`router` includes every sub-router."""

from fastapi import APIRouter

from ferryway_central.api import audit, auth, setup, users

router = APIRouter(prefix="/api/v1")
router.include_router(setup.router)
router.include_router(auth.router)
router.include_router(users.router)
router.include_router(audit.router)
