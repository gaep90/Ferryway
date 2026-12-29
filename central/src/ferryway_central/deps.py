"""FastAPI dependencies shared by routers: database session, keys, settings."""

import contextlib
from collections.abc import AsyncIterator

from fastapi import HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central.config import Settings
from ferryway_central.db.engine import name_transactions, read_session
from ferryway_central.runtime import Runtime
from ferryway_central.security.keys import KeySet

READ_METHODS = frozenset({"GET", "HEAD"})


def get_runtime(request: Request) -> Runtime:
    """The :class:`Runtime` built by the application lifespan."""
    runtime: Runtime = request.app.state.runtime
    return runtime


async def get_db(request: Request) -> AsyncIterator[AsyncSession]:
    """A session per request. Commit explicitly; uncommitted work is rolled back. In a GET
    request its transactions are read-only and never wait for a writer
    (:func:`ferryway_central.db.engine.read_session`): a GET that has something to record opens
    a session of its own for it (:func:`write_session`)."""
    factory = get_runtime(request).session_factory
    route = getattr(request.scope.get("route"), "path", "a request")
    name_transactions(f"{request.method} {route}")
    async with read_session(factory) if request.method in READ_METHODS else factory() as session:
        yield session


@contextlib.asynccontextmanager
async def write_session(request: Request, db: AsyncSession) -> AsyncIterator[AsyncSession]:
    """The request's session ``db`` where it may write, else (GET) a separate session."""
    if request.method not in READ_METHODS:
        yield db
        return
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
