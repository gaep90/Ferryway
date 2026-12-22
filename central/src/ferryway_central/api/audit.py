"""Audit log reading and export (``/api/v1/audit``, admin only)."""

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import AwareDatetime, BaseModel

from ferryway_central import audit, clock
from ferryway_central.auth.deps import AdminUser, Db, client_ip, require_admin, require_ready
from ferryway_central.db.models import Outcome
from ferryway_central.deps import write_session

router = APIRouter(
    prefix="/audit",
    tags=["audit"],
    dependencies=[Depends(require_ready), Depends(require_admin)],
)


def _filter(
    actor: str | None = None,
    action: str | None = None,
    outcome: Outcome | None = None,
    since: Annotated[AwareDatetime | None, Query(alias="from")] = None,
    until: Annotated[AwareDatetime | None, Query(alias="to")] = None,
) -> audit.AuditFilter:
    return audit.AuditFilter(actor=actor, action=action, outcome=outcome, since=since, until=until)


Filter = Annotated[audit.AuditFilter, Depends(_filter)]


class AuditPage(BaseModel):
    items: list[dict[str, Any]]
    total: int
    limit: int
    offset: int


@router.get("")
async def list_entries(
    flt: Filter,
    db: Db,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> AuditPage:
    """Entries newest first; ``from`` inclusive, ``to`` exclusive."""
    rows, total = await audit.query(db, flt, limit=limit, offset=offset)
    return AuditPage(
        items=[audit.entry_dict(e) for e in rows], total=total, limit=limit, offset=offset
    )


@router.get("/export")
async def export(
    flt: Filter,
    request: Request,
    admin: AdminUser,
    db: Db,
    format: Literal["csv", "json"] = "csv",
) -> Response:
    """All matching entries as a CSV or JSON download (the export itself is audited)."""
    if format == "csv":
        body, media = await audit.export_csv(db, flt), "text/csv; charset=utf-8"
    else:
        body, media = await audit.export_json(db, flt), "application/json"
    async with write_session(request, db) as write:
        await audit.record(
            write,
            action="audit.export",
            actor=admin.id,
            actor_name=admin.username,
            ip=client_ip(request),
            detail={"format": format},
        )
        await write.commit()
    stamp = clock.utcnow().strftime("%Y%m%dT%H%M%SZ")
    return Response(
        body,
        media_type=media,
        headers={"Content-Disposition": f'attachment; filename="ferryway-audit-{stamp}.{format}"'},
    )
