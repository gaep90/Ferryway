"""Portainer instances (``/api/v1/portainer-instances``).

Every role lists the instances (never the key). Adding, changing and removing one needs the
admin role and a step-up code (owner decision of 10 Dec: the key controls every environment);
the key is write-only. Adding or changing first checks the connection with the new settings
(``GET /api/status``, ``GET /api/endpoints``); nothing is saved when it fails. Testing,
fetching the presented certificate and listing environments need the admin role.
"""

from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy import select

from ferryway_central import audit
from ferryway_central.api.schemas import Input
from ferryway_central.auth.deps import (
    AdminUser,
    CurrentUser,
    Db,
    StepUpCode,
    client_ip,
    require_admin,
    require_ready,
    require_step_up,
)
from ferryway_central.clock import utcnow
from ferryway_central.db.models import (
    Node,
    NodeStatus,
    Outcome,
    PortainerInstance,
    PortainerMatch,
    User,
)
from ferryway_central.deps import get_keys, get_runtime
from ferryway_central.portainer import backup, instances
from ferryway_central.portainer.client import (
    TYPE_NAMES,
    CertificateInfo,
    PortainerError,
    certificate_info,
    find_address,
    presented_certificate,
    version_supported,
)
from ferryway_central.portainer.sync import InstanceAccess, PortainerSync
from ferryway_central.runtime import Runtime
from ferryway_central.security import crypto
from ferryway_central.security.keys import KeySet

router = APIRouter(
    prefix="/portainer-instances", tags=["portainer"], dependencies=[Depends(require_ready)]
)
RuntimeDep = Annotated[Runtime, Depends(get_runtime)]
Keys = Annotated[KeySet, Depends(get_keys)]
ADMIN_STEP_UP = [Depends(require_admin), Depends(require_step_up)]
Pem = Annotated[str, Field(min_length=1, max_length=16384)]


def portainer_sync(runtime: RuntimeDep) -> PortainerSync:
    if runtime.portainer is None:
        raise PortainerError("Portainer support is not available", code="unavailable", status=503)
    return runtime.portainer


Sync = Annotated[PortainerSync, Depends(portainer_sync)]


class InstanceOut(BaseModel):
    id: UUID
    name: str
    url: str
    allow_http: bool
    tls_mode: str
    """``system`` (public CAs), ``ca`` (your own CA) or ``pinned`` (Portainer's certificate)."""
    pinned_cert_sha256: str | None
    pinned_cert_not_after: datetime | None
    has_ca_pem: bool
    version: str | None
    version_supported: bool | None
    last_ok_at: datetime | None
    last_error: str | None
    created_at: datetime

    @classmethod
    def of(cls, row: PortainerInstance) -> "InstanceOut":
        pinned = certificate_info(row.pinned_cert_pem) if row.pinned_cert_pem else None
        mode = "pinned" if pinned else "ca" if row.ca_pem else "system"
        return cls(
            id=row.id,
            name=row.name,
            url=row.url,
            allow_http=row.allow_http,
            tls_mode=mode,
            pinned_cert_sha256=pinned.sha256 if pinned else None,
            pinned_cert_not_after=pinned.not_after if pinned else None,
            has_ca_pem=row.ca_pem is not None,
            version=row.version,
            version_supported=version_supported(row.version) if row.version else None,
            last_ok_at=row.last_ok_at,
            last_error=row.last_error,
            created_at=row.created_at,
        )


async def _get(db: Db, instance_id: UUID) -> PortainerInstance:
    row = await db.get(PortainerInstance, instance_id)
    if row is None:
        raise PortainerError("Portainer instance not found", code="not_found", status=404)
    return row


async def _refused(
    db: Db, request: Request, admin: User, action: str, target: str | None, err: Exception
) -> None:
    actor, name = admin.id, admin.username
    await db.rollback()
    await audit.record(
        db,
        action=action,
        outcome=Outcome.FAILURE,
        actor=actor,
        actor_name=name,
        target=target,
        ip=client_ip(request),
        detail={"reason": getattr(err, "code", "refused")},
    )
    await db.commit()


class TestOut(BaseModel):
    version: str
    supported: bool
    environment_count: int


async def _check(sync: PortainerSync, settings: instances.Settings, instance_id: UUID) -> TestOut:
    access = InstanceAccess(
        id=instance_id,
        name=settings.name,
        url=settings.url,
        api_key=settings.api_key,
        allow_http=settings.allow_http,
        pinned_cert_pem=settings.pinned_cert_pem,
        ca_pem=settings.ca_pem,
    )
    async with sync.client(access) as client:
        version = await client.version()
        envs = await client.environments()
    return TestOut(
        version=version, supported=version_supported(version), environment_count=len(envs)
    )


@router.get("")
async def list_instances(_user: CurrentUser, db: Db) -> list[InstanceOut]:
    rows = await db.scalars(select(PortainerInstance).order_by(PortainerInstance.name))
    return [InstanceOut.of(r) for r in rows]


class InstanceIn(Input):
    name: Annotated[str, Field(min_length=1, max_length=64)]
    url: Annotated[str, Field(min_length=1, max_length=512)]
    api_key: Annotated[str, Field(min_length=1, max_length=512)]
    allow_http: bool = False
    pinned_cert_pem: Pem | None = None
    ca_pem: Pem | None = None


class InstancePatch(Input):
    name: Annotated[str, Field(min_length=1, max_length=64)] | None = None
    url: Annotated[str, Field(min_length=1, max_length=512)] | None = None
    api_key: Annotated[str, Field(min_length=1, max_length=512)] | None = None
    """Left out: the stored key is kept."""
    allow_http: bool | None = None
    pinned_cert_pem: Pem | None = None
    ca_pem: Pem | None = None


async def _name_free(db: Db, name: str, own: UUID | None) -> None:
    other = await db.scalar(select(PortainerInstance).where(PortainerInstance.name == name))
    if other is not None and other.id != own:
        raise PortainerError("another instance has this name", code="name_taken", status=409)


@router.post("", status_code=201, dependencies=[Depends(require_admin)])
async def create_instance(
    body: InstanceIn,
    request: Request,
    admin: AdminUser,
    db: Db,
    keys: Keys,
    sync: Sync,
) -> InstanceOut:
    row = PortainerInstance()
    try:
        settings = instances.validate(
            name=body.name,
            url=body.url,
            api_key=body.api_key,
            allow_http=body.allow_http,
            pinned_cert_pem=body.pinned_cert_pem,
            ca_pem=body.ca_pem,
        )
        await _name_free(db, settings.name, None)
        await db.commit()  # no transaction open while Portainer is called
        tested = await _check(sync, settings, row.id)
    except PortainerError as err:
        await _refused(db, request, admin, "portainer.create", None, err)
        raise
    row.name = settings.name
    row.url = settings.url
    row.allow_http = settings.allow_http
    row.pinned_cert_pem = settings.pinned_cert_pem
    row.ca_pem = settings.ca_pem
    row.version = tested.version or None
    row.last_ok_at = utcnow()
    crypto.seal(keys.db_secrets, row, "api_key", settings.api_key.encode("utf-8"))
    try:
        await _name_free(db, settings.name, None)  # again: another request may have added it
        db.add(row)
    except PortainerError as err:
        await _refused(db, request, admin, "portainer.create", None, err)
        raise
    await db.flush()
    await backup.ensure_settings(db, row.id)
    await audit.record(
        db,
        action="portainer.create",
        actor=admin.id,
        actor_name=admin.username,
        target=f"portainer:{row.id}",
        ip=client_ip(request),
        detail={"name": row.name, "url": row.url, "tls_mode": InstanceOut.of(row).tls_mode},
    )
    await db.commit()
    sync.trigger()
    return InstanceOut.of(row)


@router.patch("/{instance_id}", dependencies=[Depends(require_admin)])
async def update_instance(
    instance_id: UUID,
    body: InstancePatch,
    request: Request,
    admin: AdminUser,
    db: Db,
    keys: Keys,
    sync: Sync,
) -> InstanceOut:
    target = f"portainer:{instance_id}"
    given = body.model_fields_set
    try:
        row = await _get(db, instance_id)
        current_key = crypto.unseal(keys.db_secrets, row, "api_key").decode("utf-8")
        pinned = body.pinned_cert_pem if "pinned_cert_pem" in given else row.pinned_cert_pem
        ca = body.ca_pem if "ca_pem" in given else row.ca_pem
        if body.pinned_cert_pem and "ca_pem" not in given:
            ca = None
        if body.ca_pem and "pinned_cert_pem" not in given:
            pinned = None
        settings = instances.validate(
            name=body.name if body.name is not None else row.name,
            url=body.url if body.url is not None else row.url,
            api_key=body.api_key if body.api_key is not None else current_key,
            allow_http=body.allow_http if body.allow_http is not None else row.allow_http,
            pinned_cert_pem=pinned,
            ca_pem=ca,
        )
        if body.api_key is None and (
            settings.url != row.url
            or settings.allow_http != row.allow_http
            or settings.pinned_cert_pem != row.pinned_cert_pem
            or settings.ca_pem != row.ca_pem
        ):
            # The stored key is sent only where it was confirmed: a new address or a weaker
            # trust would hand it to another server.
            raise PortainerError(
                "enter the API key again to change the address or the certificate",
                code="api_key_required",
                status=422,
            )
        await _name_free(db, settings.name, row.id)
        await db.commit()
        tested = await _check(sync, settings, row.id)
    except PortainerError as err:
        await _refused(db, request, admin, "portainer.update", target, err)
        raise
    row = await _get(db, instance_id)
    changed = sorted(f for f in given if f != "api_key") + (["api_key"] if body.api_key else [])
    row.name = settings.name
    row.url = settings.url
    row.allow_http = settings.allow_http
    row.pinned_cert_pem = settings.pinned_cert_pem
    row.ca_pem = settings.ca_pem
    row.version = tested.version or row.version
    row.last_error = None
    if body.api_key is not None:
        crypto.seal(keys.db_secrets, row, "api_key", settings.api_key.encode("utf-8"))
    await audit.record(
        db,
        action="portainer.update",
        actor=admin.id,
        actor_name=admin.username,
        target=target,
        ip=client_ip(request),
        detail={"name": row.name, "changed": [c.replace("api_key", "key") for c in changed]},
    )
    await db.commit()
    sync.trigger()
    return InstanceOut.of(row)


class ConfirmIn(Input):
    name: Annotated[str, Field(min_length=1, max_length=64)]
    """The instance name, typed again."""


@router.delete("/{instance_id}", dependencies=ADMIN_STEP_UP)
async def delete_instance(
    instance_id: UUID,
    body: ConfirmIn,
    request: Request,
    admin: AdminUser,
    step_up: StepUpCode,
    db: Db,
    sync: Sync,
) -> dict[str, Any]:
    """Remove the instance; nodes, stacks and pending enrolments linked to it are unlinked."""
    target = f"portainer:{instance_id}"
    try:
        row = await _get(db, instance_id)
        if not instances.has_name(row, body.name):
            raise PortainerError(
                "type the instance name exactly to confirm", code="name_mismatch", status=422
            )
    except PortainerError as err:
        await _refused(db, request, admin, "portainer.delete", target, err)
        raise
    name = row.name
    unlinked = await instances.unlink(db, row.id)
    await db.delete(row)
    await step_up.spend(db)
    await audit.record(
        db,
        action="portainer.delete",
        actor=admin.id,
        actor_name=admin.username,
        target=target,
        ip=client_ip(request),
        detail={"name": name},
    )
    await db.commit()
    sync.reread_soon(unlinked)
    return {"id": str(instance_id), "name": name}


@router.post("/{instance_id}/test")
async def test_instance(
    instance_id: UUID, request: Request, admin: AdminUser, db: Db, keys: Keys, sync: Sync
) -> TestOut:
    target = f"portainer:{instance_id}"
    row = await _get(db, instance_id)
    current_key = crypto.unseal(keys.db_secrets, row, "api_key").decode("utf-8")
    settings = instances.Settings(
        row.name, row.url, current_key, row.allow_http, row.pinned_cert_pem, row.ca_pem
    )
    await db.commit()
    try:
        tested = await _check(sync, settings, instance_id)
    except PortainerError as err:
        await _refused(db, request, admin, "portainer.test", target, err)
        row = await _get(db, instance_id)
        row.last_error = str(err)[:512]
        await db.commit()
        raise
    row = await _get(db, instance_id)
    row.version = tested.version or row.version
    row.last_ok_at = utcnow()
    row.last_error = None
    await audit.record(
        db,
        action="portainer.test",
        actor=admin.id,
        actor_name=admin.username,
        target=target,
        ip=client_ip(request),
        detail={"version": tested.version, "environments": tested.environment_count},
    )
    await db.commit()
    return tested


class CertificateIn(Input):
    url: Annotated[str, Field(min_length=1, max_length=512)]


class CertificateOut(BaseModel):
    sha256: str
    subject: str
    san: list[str]
    not_after: datetime
    pem: str

    @classmethod
    def of(cls, info: CertificateInfo) -> "CertificateOut":
        return cls(
            sha256=info.sha256,
            subject=info.subject,
            san=info.san,
            not_after=info.not_after,
            pem=info.pem,
        )


@router.post("/certificate", dependencies=[Depends(require_admin)])
async def fetch_certificate(body: CertificateIn) -> CertificateOut:
    """The certificate the address presents (TLS handshake only: no request, no key, nothing
    stored). The administrator compares the fingerprint and sends the PEM back to trust it."""
    return CertificateOut.of(await presented_certificate(body.url))


class AddressIn(Input):
    address: Annotated[str, Field(min_length=1, max_length=512)]


class AddressOut(BaseModel):
    url: str
    certificate: CertificateOut | None
    """Set when no public authority vouches for it: the administrator compares and trusts it."""


@router.post("/address", dependencies=[Depends(require_admin)])
async def complete_address(body: AddressIn) -> AddressOut:
    """The full address for one typed without ``https://``: HTTPS is tried first, then HTTP.
    No key is sent and nothing is stored."""
    found = await find_address(body.address)
    cert = found.certificate
    return AddressOut(url=found.url, certificate=CertificateOut.of(cert) if cert else None)


class EnvironmentOut(BaseModel):
    id: int
    name: str
    type: int
    type_name: str
    supported: bool
    """Types 1 (Docker API or socket) and 2 (Portainer Agent on Docker) only."""
    status: int
    """1 up, 2 down."""
    engine_id: str | None
    node_id: UUID | None
    node_name: str | None
    match: str | None
    """``matched``; ``duplicate_engine_id`` when the engine ID is in two environments or on
    two nodes; None when no node has it."""


@router.get("/{instance_id}/environments", dependencies=[Depends(require_admin)])
async def list_environments(instance_id: UUID, db: Db, sync: Sync) -> list[EnvironmentOut]:
    await _get(db, instance_id)
    nodes = list(
        await db.scalars(
            select(Node).where(Node.deleted_at.is_(None), Node.status == NodeStatus.ACTIVE.value)
        )
    )
    await db.commit()
    access = await sync.access(instance_id)
    views = await sync.environment_views(access)
    engine_envs: dict[str, int] = {}
    for view in views:
        if view.engine_id:
            engine_envs[view.engine_id] = engine_envs.get(view.engine_id, 0) + 1
    out = []
    for view in views:
        env = view.environment
        owners = [n for n in nodes if view.engine_id and n.docker_engine_id == view.engine_id]
        match = None
        if owners:
            # Duplicates in this instance are seen here; the same engine in another
            # instance only by the sync, which counts every instance and records it on the
            # node (or links the node there): take that too, so this list and the node agree.
            owner = owners[0]
            dup = (
                len(owners) > 1
                or engine_envs.get(view.engine_id or "", 0) > 1
                or owner.portainer_match == PortainerMatch.DUPLICATE_ENGINE_ID.value
                or (
                    owner.portainer_instance_id is not None
                    and (owner.portainer_instance_id, owner.portainer_endpoint_id)
                    != (instance_id, env.id)
                )
            )
            match = "duplicate_engine_id" if dup else "matched"
        out.append(
            EnvironmentOut(
                id=env.id,
                name=env.name,
                type=env.type,
                type_name=TYPE_NAMES.get(env.type, "unknown"),
                supported=env.supported,
                status=env.status,
                engine_id=view.engine_id,
                node_id=owners[0].id if len(owners) == 1 else None,
                node_name=owners[0].name if len(owners) == 1 else None,
                match=match,
            )
        )
    return out
