"""Invented inventory content for stage 4 tests (no value of a real installation)."""

from typing import Any

from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb

ENGINE_ID = "ABCD:EFGH:IJKL"  # the fake agent's Hello engine ID (tests/agents.py)


def container(
    name: str,
    cid: str,
    *,
    image: str = "busybox:1.37",
    project: str | None = None,
    service: str = "",
    config_hash: str = "h1",
    working_dir: str = "/srv/example/app",
    created: int = 1_000,
    mounts: list[pb.InvMount] | None = None,
    networks: list[str] | None = None,
    oneoff: bool = False,
    state: str = "running",
    health: str = "",
) -> pb.InvContainer:
    c = pb.InvContainer(
        id=cid,
        name=name,
        image_ref=image,
        image_id="sha256:" + cid[:4] * 16,
        state=state,
        health=health,
        restart_policy="unless-stopped",
        created_unix_ms=created,
        mounts=mounts or [],
        networks=networks or [],
    )
    if project is not None:
        c.compose.CopyFrom(
            pb.ComposeLabels(
                project=project,
                service=service,
                working_dir=working_dir,
                config_files=[f"{working_dir}/compose.yaml"],
                container_number=0 if oneoff else 1,
                oneoff=oneoff,
                config_hash=config_hash,
                compose_version="5.8.0",
            )
        )
    return c


def compose_stack(project: str, *containers: pb.InvContainer) -> pb.InvStack:
    return pb.InvStack(
        key=f"compose:{project}",
        kind=pb.STACK_KIND_COMPOSE_PROJECT,
        name=project,
        containers=list(containers),
    )


def single_stack(c: pb.InvContainer) -> pb.InvStack:
    return pb.InvStack(
        key=f"container:{c.name}",
        kind=pb.STACK_KIND_SINGLE_CONTAINER,
        name=c.name,
        containers=[c],
    )


def bind(source: str, dest: str, *, system: bool = False, ro: bool = False) -> pb.InvMount:
    return pb.InvMount(
        type=pb.MOUNT_TYPE_BIND,
        source=source,
        destination=dest,
        read_only=ro,
        system_path=system,
        system_reason=source if system else "",
    )


def volume(name: str, dest: str) -> pb.InvMount:
    return pb.InvMount(type=pb.MOUNT_TYPE_VOLUME, source=name, destination=dest)


def inventory(
    stacks: list[pb.InvStack],
    *,
    inventory_id: str = "inv-1",
    operation_id: str = "",
    volumes: list[pb.InvVolume] | None = None,
    networks: list[pb.InvNetwork] | None = None,
) -> pb.Inventory:
    return pb.Inventory(
        inventory_id=inventory_id,
        taken_at_unix_ms=1_700_000_000_000,
        operation_id=operation_id,
        chunk_index=0,
        chunk_count=1,
        host=pb.InventoryHost(
            docker_root_dir="/var/lib/docker", image_store="containerd", api_version="1.52"
        ),
        stacks=stacks,
        volumes=volumes or [],
        networks=networks or [],
        excluded_ferryway_containers=1,
    )


def default_inventory(**kw: Any) -> pb.Inventory:
    """A Compose project (app + db, with a volume, a bind and a system bind), a standalone
    container and an NFS volume."""
    app = container(
        "example-app-1",
        "a" * 64,
        image="registry.example.test/team/web:2.1",
        project="example",
        service="app",
        config_hash="hash-app",
        mounts=[
            bind("/srv/example/app/data", "/data"),
            bind("/var/run/docker.sock", "/var/run/docker.sock", system=True),
        ],
        networks=["example_default"],
    )
    db = container(
        "example-db-1",
        "b" * 64,
        image="postgres:18-alpine",
        project="example",
        service="db",
        config_hash="hash-db",
        mounts=[
            volume("example_pgdata", "/var/lib/postgresql/data"),
            volume("example_nfs", "/nfs"),
        ],
        networks=["example_default"],
    )
    single = container(
        "tool-example",
        "c" * 64,
        image="busybox:1.37",
        mounts=[volume("tool-data", "/data"), bind("/etc/localtime", "/etc/localtime", ro=True)],
    )
    return inventory(
        [compose_stack("example", app, db), single_stack(single)],
        volumes=[
            pb.InvVolume(
                name="example_pgdata",
                driver="local",
                kind=pb.VOLUME_KIND_LOCAL,
                compose_project="example",
                compose_volume="pgdata",
            ),
            pb.InvVolume(
                name="example_nfs",
                driver="local",
                kind=pb.VOLUME_KIND_NFS,
                compose_project="example",
            ),
            pb.InvVolume(name="tool-data", driver="local", kind=pb.VOLUME_KIND_LOCAL),
            pb.InvVolume(
                name="orphan_cache",
                driver="local",
                kind=pb.VOLUME_KIND_LOCAL,
                compose_project="orphan",
            ),
        ],
        networks=[
            pb.InvNetwork(
                id="n1", name="example_default", driver="bridge", compose_project="example"
            )
        ],
        **kw,
    )
