"""Browse a copy and download from it (``/api/v1``; phase 3). Administrators only: a copy holds
the data of the stack. Opening one takes a step-up code and gives a ticket for this user."""

from collections.abc import AsyncGenerator, AsyncIterator
from datetime import datetime
from typing import Annotated
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from starlette.types import Receive, Scope, Send

from ferryway_central import audit
from ferryway_central.auth.deps import (
    AdminUser,
    Db,
    StepUpCode,
    client_ip,
    require_admin,
    require_ready,
    require_step_up,
)
from ferryway_central.browse.service import CopyBrowser
from ferryway_central.deps import get_runtime
from ferryway_central.runtime import Runtime
from ferryway_central.stacks.errors import StackError

router = APIRouter(tags=["browse a copy"], dependencies=[Depends(require_ready)])


def browser(runtime: Annotated[Runtime, Depends(get_runtime)]) -> CopyBrowser:
    if runtime.copy_browser is None:
        raise StackError("copies cannot be browsed now", code="unavailable", status=503)
    return runtime.copy_browser


Browser = Annotated[CopyBrowser, Depends(browser)]
Token = Annotated[str, Query(min_length=1, max_length=100)]
CopyPath = Annotated[str, Query(min_length=1, max_length=4096)]


class ItemOut(BaseModel):
    kind: str
    name: str
    path: str


class BrowseOut(BaseModel):
    ticket: str
    items: list[ItemOut]


class EntryOut(BaseModel):
    name: str
    kind: str
    """``dir``, ``file``, ``symlink`` or ``other``; only the first two can be downloaded."""
    path: str
    size: int | None
    modified: datetime | None


class FolderOut(BaseModel):
    path: str
    entries: list[EntryOut]
    truncated: bool


@router.post(
    "/copies/{copy_id}/browse", dependencies=[Depends(require_admin), Depends(require_step_up)]
)
async def open_copy(
    copy_id: UUID,
    request: Request,
    admin: AdminUser,
    step_up: StepUpCode,
    db: Db,
    service: Browser,
) -> BrowseOut:
    target = await service.target(db, copy_id)
    await step_up.spend(db)
    await audit.record(
        db,
        action="copy.browse",
        actor=admin.id,
        actor_name=admin.username,
        target=f"copy:{copy_id}",
        ip=client_ip(request),
    )
    user_id = admin.id
    await db.commit()
    return BrowseOut(
        ticket=service.issue(user_id, copy_id),
        items=[ItemOut(kind=i.kind, name=i.name, path=i.path) for i in target.items],
    )


@router.get("/copies/{copy_id}/files")
async def list_folder(
    copy_id: UUID, ticket: Token, path: CopyPath, admin: AdminUser, db: Db, service: Browser
) -> FolderOut:
    service.use(ticket, admin.id, copy_id)
    target = await service.target(db, copy_id)
    await db.commit()  # no transaction stays open while restic reads
    entries, truncated = await service.folder(target, path)
    return FolderOut(
        path=path,
        entries=[
            EntryOut(name=e.name, kind=e.kind, path=e.path, size=e.size, modified=e.modified)
            for e in entries
        ],
        truncated=truncated,
    )


class _Download(StreamingResponse):
    """Closes the stream however the response ends, also when it never started: the stream holds
    the repository and the restic process."""

    def __init__(self, first: bytes, rest: AsyncGenerator[bytes], headers: dict[str, str]) -> None:
        async def content() -> AsyncIterator[bytes]:
            yield first
            async for chunk in rest:
                yield chunk

        super().__init__(content(), media_type="application/octet-stream", headers=headers)
        self._rest = rest

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self._rest.aclose()


def disposition(name: str) -> str:
    """RFC 6266: an ASCII fallback and the real name, percent-encoded."""
    safe = [c.isascii() and c.isprintable() and c not in '"\\/%' for c in name]
    plain = "".join(c if ok else "_" for c, ok in zip(name, safe, strict=True))
    return f"attachment; filename=\"{plain}\"; filename*=UTF-8''{quote(name, safe='')}"


@router.get("/copies/{copy_id}/download")
async def download(
    copy_id: UUID,
    ticket: Token,
    path: CopyPath,
    request: Request,
    admin: AdminUser,
    db: Db,
    service: Browser,
    runtime: Annotated[Runtime, Depends(get_runtime)],
) -> StreamingResponse:
    """The file, or a zip of the folder. A failure halfway cuts the connection."""
    service.use(ticket, admin.id, copy_id)
    actor, name = admin.id, admin.username
    target = await service.target(db, copy_id)
    await db.commit()
    entry, first, rest = await service.download(target, path)
    try:
        # A GET reads in a read-only transaction: the record gets a short one of its own.
        async with runtime.session_factory() as record:
            await audit.record(
                record,
                action="copy.download",
                actor=actor,
                actor_name=name,
                target=f"copy:{copy_id}",
                ip=client_ip(request),
                detail={"path": path, "kind": entry.kind},
            )
            await record.commit()
        headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
        if entry.kind == "file":
            headers["Content-Length"] = str(entry.size or 0)
            headers["Content-Disposition"] = disposition(entry.name)
        else:
            headers["Content-Disposition"] = disposition(f"{entry.name}.zip")
        return _Download(first, rest, headers)
    except BaseException:
        await rest.aclose()
        raise
