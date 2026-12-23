"""An arrival node that remembers what is on it and applies the agent's rules (``check.go``,
``volumes.go``, ``data.go``): a volume is recognised by its label only, an existing one keeps the
labels it has, and nothing is written over a target that is not empty without the item's leave.
Every value is invented."""

from typing import Any

from ferryway_central.migration import model as m
from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb
from tests.migration_fixtures import arrival_check
from tests.restore_fixtures import default_answer


class Arrival:
    def __init__(self) -> None:
        self.volumes: dict[str, str] = {}
        """Name -> the migration label it was created with ("" when it has none)."""
        self.full: set[str] = set()
        """Volumes and folders with something in them."""
        self.fail_after: int | None = None
        """The next ``restore.data`` stops after it began to write this many items."""

    @property
    def answers(self) -> dict[str, Any]:
        return {
            m.TYPE_CHECK: self.check,
            "restore.volume.create": self.create,
            "restore.data": self.data,
        }

    def check(self, op: pb.Operation) -> pb.OperationResult:
        p = op.migration_check
        answer = arrival_check(op)
        r = answer.migration_check
        for name in r.names:
            if name.kind != "volume" or name.name not in self.volumes:
                name.status = pb.MIGRATION_NAME_STATUS_FREE
                name.own_migration_id = ""
                continue
            label = self.volumes[name.name]
            if label and label in p.own_migration_ids:
                name.status, name.own_migration_id = pb.MIGRATION_NAME_STATUS_VOLUME_OWN, label
            elif name.name in self.full:
                name.status = pb.MIGRATION_NAME_STATUS_VOLUME_NOT_EMPTY
            else:
                name.status = pb.MIGRATION_NAME_STATUS_VOLUME_EMPTY
        for path in r.paths:
            if path.path in self.full:
                path.status = (
                    pb.MIGRATION_PATH_STATUS_OWN
                    if path.path in p.own_paths
                    else pb.MIGRATION_PATH_STATUS_NON_EMPTY
                )
        return answer

    def create(self, op: pb.Operation) -> pb.OperationResult | None:
        p = op.restore_volume_create
        answer = default_answer(op)
        assert answer is not None
        if p.name in self.volumes:
            answer.restore_volume_create.created = False
            answer.restore_volume_create.existed = True
        else:
            self.volumes[p.name] = p.labels.get(m.MIGRATION_LABEL, "")
        return answer

    def data(self, op: pb.Operation) -> pb.OperationResult | None:
        p = op.restore_data
        refused = [
            i
            for i in p.items
            if (i.target or i.source) in self.full
            and not (i.overwrite_nonempty or p.overwrite_nonempty)
        ]
        if refused:
            return pb.OperationResult(
                outcome=pb.OPERATION_OUTCOME_FAILED,
                detail="target_not_empty",
                restore_data=pb.RestoreDataResult(
                    failure=pb.RESTORE_FAILURE_TARGET_NOT_EMPTY,
                    items=[
                        pb.RestoreItemResult(kind=i.kind, source=i.source, target=i.target)
                        for i in p.items
                    ],
                ),
            )
        if self.fail_after is not None:
            began, self.fail_after = self.fail_after, None
            items = []
            for n, i in enumerate(p.items):
                if n < began:
                    self.full.add(i.target or i.source)
                items.append(
                    pb.RestoreItemResult(
                        kind=i.kind, source=i.source, target=i.target, write_started=n < began
                    )
                )
            return pb.OperationResult(
                outcome=pb.OPERATION_OUTCOME_FAILED,
                restore_data=pb.RestoreDataResult(failure=pb.RESTORE_FAILURE_RESTIC, items=items),
            )
        for i in p.items:
            self.full.add(i.target or i.source)
        return default_answer(op)


__all__ = ["Arrival"]
