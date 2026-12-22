"""What of the new node (and of Portainer) is the migration's own: what the earlier attempts of
the same migration left there, what a ``restore.data`` really wrote, and which Portainer stack
may be deleted. A stack of Portainer is never deleted by its number alone: the numbers start
again when Portainer is installed again, and the node may be linked to another instance."""

from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central import audit
from ferryway_central.clock import utcnow
from ferryway_central.db.engine import read_session
from ferryway_central.db.models import Node, Operation, OperationStatus
from ferryway_central.db.models_migration import StackMigration
from ferryway_central.migration import plan as mp
from ferryway_central.portainer.client import PortainerClient, PortainerError

if TYPE_CHECKING:
    from ferryway_central.migration.service import MigrationService

CHAIN_LIMIT = 50
OTHER_INSTANCE = "other_instance"
"""Why a Portainer stack was left: the node is linked to another Portainer now, or to none."""
AMBIGUOUS = "portainer_ambiguous"


# --- earlier attempts ----------------------------------------------------------------------------


async def attempts(db: AsyncSession, mig: StackMigration) -> list[StackMigration]:
    """The migrations this one tries again, the last one first (through every "Try again")."""
    found: list[StackMigration] = []
    seen = {mig.id}
    wanted = mig.retry_of
    while wanted is not None and wanted not in seen and len(found) < CHAIN_LIMIT:
        seen.add(wanted)
        row = await db.get(StackMigration, wanted)
        if row is None:
            break
        found.append(row)
        wanted = row.retry_of
    return found


def filled(rows: list[StackMigration], kind: str) -> list[str]:
    """The volumes or folders these migrations wrote on the new node."""
    return sorted({n for r in rows for n in mp.ledger_names(r.arrival_objects, kind, filled=True)})


def written(mig: StackMigration, earlier: list[StackMigration]) -> dict[tuple[str, str], int]:
    """How much of the data is on the new node already: the last attempt that wrote an item
    counts."""
    out: dict[tuple[str, str], int] = {}
    for row in (*reversed(earlier), mig):
        out.update(mp.written_bytes(row.arrival_objects))
    return out


def own_images(mig: StackMigration, earlier: list[StackMigration]) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    for row in (*reversed(earlier), mig):
        out.update(mp.own_images(row.arrival_objects))
    return out


def take_over(mig: StackMigration, earlier: list[StackMigration]) -> None:
    """The volumes and folders of the accepted rows "left by an earlier attempt" become this
    migration's: the pre-copy may write over exactly those. Called when the pre-copy is
    accepted, so with every yellow row accepted."""
    now = utcnow()
    sizes = written(mig, earlier)
    for row in (mig.preflight or {}).get("checks") or []:
        if row["check"] not in ("names", "binds") or row["outcome"] != "earlier_attempt":
            continue
        for item in (row.get("params") or {}).get("items") or []:
            kind, name = (
                (str(item.get("kind")), str(item.get("name")))
                if isinstance(item, dict)
                else ("bind", str(item))
            )
            if kind in ("volume", "bind"):
                size = sizes.get((kind, name))
                mig.arrival_objects = mp.ledger_add(
                    mig.arrival_objects,
                    kind,
                    name,
                    created=False,
                    filled=True,
                    at=now,
                    **({"bytes": size} if size else {}),
                )


def written_items(child: Operation) -> list[dict[str, Any]]:
    """The items a finished ``restore.data`` wrote, or began to write, with the ``bytes`` it
    says are there now (the whole item when it is done, else what was written before it
    stopped; None: not said). A refusal ("not empty")
    wrote nothing: what is there is somebody else's. All of them when the outcome is not
    known."""
    items = (child.params or {}).get("items") or []
    if child.sent_at is None or (child.result or {}).get("rejected"):
        return []
    result = child.result or {}
    told = {
        str(i.get("source")): int(i.get("total_bytes" if i.get("done") else "bytes_restored") or 0)
        for i in result.get("items") or []
        if i.get("write_started") or i.get("done")
    }
    if child.status == OperationStatus.SUCCEEDED.value or not result.get("from_agent"):
        return [{**it, "bytes": told.get(it["source"])} for it in items]
    return [{**it, "bytes": told[it["source"]]} for it in items if it["source"] in told]


async def note_written(svc: "MigrationService", mid: UUID, child: Operation) -> None:
    """Note in the ledger what a ``restore.data`` on the new node filled."""
    items = written_items(child)
    if not items:
        return
    now = utcnow()
    async with svc.runtime.session_factory() as db:
        mig = await db.get(StackMigration, mid, with_for_update=True)
        assert mig is not None
        before = mp.written_bytes(mig.arrival_objects)
        for it in items:
            size = it["bytes"]
            if size is not None and child.status != OperationStatus.SUCCEEDED.value:
                # Stopped partway over what an earlier restore had written: that is still there.
                size = max(size, before.get((it["kind"], it["target"]), 0))
            mig.arrival_objects = mp.ledger_add(
                mig.arrival_objects,
                it["kind"],
                it["target"],
                created=False,
                filled=True,
                at=now,
                **({"bytes": size} if size is not None else {}),
            )
        await db.commit()


# --- the Portainer stack -------------------------------------------------------------------------


def same_name(stack: str, project: str) -> bool:
    """Portainer keeps the name as typed, Docker the project in lower case."""
    return stack.lower() == project.lower()


async def delete_stack(
    client: PortainerClient, endpoint: int, stack_id: int | None, project: str
) -> Literal["deleted", "gone"]:
    """Delete the Portainer stack of ``project`` on this environment: by its number when the
    stack of that number has this name and environment, otherwise the one of that name."""
    found: int | None = None
    if stack_id is not None:
        try:
            noted = await client.stack(stack_id)
        except PortainerError as err:
            if err.code != "not_found":
                raise
        else:
            if noted.endpoint_id == endpoint and same_name(noted.name, project):
                found = noted.id
    if found is None:
        named = [
            s
            for s in await client.stacks(endpoint)
            if s.endpoint_id == endpoint and same_name(s.name, project)
        ]
        if not named:
            return "gone"
        if len(named) > 1:
            raise PortainerError("several stacks have this name", code=AMBIGUOUS)
        found = named[0].id
    return "deleted" if await client.delete_stack(found, endpoint) else "gone"


def refusal(err: PortainerError) -> str:
    """The failure reason of a deletion Portainer did not do."""
    if err.code == OTHER_INSTANCE:
        return "portainer_other_instance"
    return AMBIGUOUS if err.code == AMBIGUOUS else "portainer_unavailable"


async def other_instance(db: AsyncSession, node_id: UUID, noted: UUID | None) -> bool:
    """The node is not managed any more by the Portainer that has the stack: nothing is asked
    of the one that manages it now."""
    if noted is None:
        return False
    node = await db.get(Node, node_id)
    return node is None or node.portainer_instance_id != noted


def arrival_instance(mig: StackMigration) -> UUID | None:
    """The Portainer this migration created its stack on."""
    for entry in mig.arrival_objects or []:
        if entry.get("kind") == "portainer_stack" and entry.get("instance"):
            return UUID(str(entry["instance"]))
    bag = mig.result or {}
    text = bag.get("portainer_instance_id") or (bag.get("arrival_portainer") or {}).get("instance")
    return UUID(str(text)) if text else None


async def remove_portainer_first(svc: "MigrationService", op_id: UUID) -> bool:
    """The first part of "Remove what was left": the Portainer stack, before the containers
    (a start or redeploy there would bring them back). The operation was accepted already; it
    ends failed, with nothing removed, when Portainer does not do it. True: go on (with the
    node away nothing is asked of Portainer: both or nothing)."""
    async with read_session(svc.runtime.session_factory) as db:
        op = await db.get(Operation, op_id)
        if op is None or op.status != OperationStatus.PENDING.value:
            return False
        assert op.migration_id is not None
        mid, user = op.migration_id, op.requested_by
        mig = await db.get(StackMigration, mid)
        assert mig is not None
        project = next(iter(mp.ledger_names(mig.arrival_objects, "portainer_stack")), "")
        if not (op.params or {}).get("portainer_first") or not project:
            return True
        if not svc._connected(op.node_id):
            return True
        stack_id = mig.portainer_stack_id_created
        elsewhere = await other_instance(db, mig.target_node_id, arrival_instance(mig))
        found = None if elsewhere else await svc._portainer_of(db, mig.target_node_id)
        by = (mig.result or {}).get("remove_by") or {}
    try:
        if elsewhere:
            raise PortainerError("the node has another Portainer now", code=OTHER_INSTANCE)
        if found is None or svc.runtime.portainer is None:
            raise PortainerError("no Portainer on this node", code="unreachable")
        access, endpoint = found
        async with svc.runtime.portainer.client(access) as client:
            outcome = await delete_stack(client, endpoint, stack_id, project)
    except PortainerError as err:
        async with svc.runtime.session_factory() as db:
            op = await db.get(Operation, op_id, with_for_update=True)
            if op is not None and op.status == OperationStatus.PENDING.value:
                await svc.finalize_child(db, op, OperationStatus.FAILED, refusal(err), utcnow())
                await db.commit()
                svc.child_final(op_id, None, mid)
        return False
    async with svc.runtime.session_factory() as db:
        row = await db.get(StackMigration, mid, with_for_update=True)
        op = await db.get(Operation, op_id, with_for_update=True)
        assert row is not None and op is not None
        op.params = {**(op.params or {}), "portainer_first": False}
        row.arrival_objects = [
            e for e in row.arrival_objects or [] if e.get("kind") != "portainer_stack"
        ]
        row.portainer_stack_id_created = None
        if outcome == "deleted":
            await audit.record(
                db,
                action="migration.portainer_deleted",
                actor=user,
                actor_name=by.get("name"),
                ip=by.get("ip"),
                target=f"stack:{row.stack_id}",
                detail={"migration": str(mid), "stack": project, "operation": str(op_id)},
            )
        await db.commit()
    return True


__all__ = [
    "OTHER_INSTANCE",
    "arrival_instance",
    "attempts",
    "delete_stack",
    "filled",
    "note_written",
    "other_instance",
    "refusal",
    "remove_portainer_first",
    "take_over",
    "written_items",
]
