"""FastAPI dependencies shared by routers: database session, keys, settings."""

from collections.abc import AsyncIterator

from fastapi import HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central.config import Settings
from ferryway_central.runtime import Runtime
from ferryway_central.security.keys import KeySet


def get_runtime(request: Request) -> Runtime:
    """The :class:`Runtime` built by the application lifespan."""
    runtime: Runtime = request.app.state.runtime
    return runtime


async def get_db(request: Request) -> AsyncIterator[AsyncSession]:
    """A session per request. Commit explicitly; uncommitted work is rolled back."""
    async with get_runtime(request).session_factory() as session:
        yield session


def get_settings(request: Request) -> Settings:
    return get_runtime(request).settings


def get_keys(request: Request) -> KeySet:
    """The loaded key set; 503 while the master key does not exist yet (setup mode)."""
    keys = get_runtime(request).keys
    if keys is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "setup not completed")
    return keys
