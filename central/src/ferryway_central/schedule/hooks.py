"""After-run hook registry of the backup rounds (stage 8 design: ``schedule.hooks.after_run``).

Hooks registered here run after every closed run, in registration order, before the hooks
registered on the service (``ScheduleService.after_run``, where the lifespan puts the stage 11
catalog copy). So stage 9's retention ``forget`` registered here runs before the catalog copy,
which then reflects the forgotten copies. A hook receives a
:class:`~ferryway_central.schedule.finish.FinishedRun`; one that fails is logged and does not
stop the next. A lifespan that registers a hook removes it at shutdown (:func:`remove`, with the
same object it registered), so a second application in the same process (tests) does not
inherit it.

Stage 9's ``MaintenanceService.after_round(stack_ids)`` takes the stacks, not the run: register
it through :func:`for_stacks`::

    forget = hooks.for_stacks(runtime.maintenance.after_round)
    hooks.after_run(forget)
    ...
    hooks.remove(forget)
"""

from collections.abc import Awaitable, Callable, Iterable
from uuid import UUID

from ferryway_central.schedule.finish import AfterRunHook, FinishedRun

_registered: list[AfterRunHook] = []


def after_run(callback: AfterRunHook) -> None:
    _registered.append(callback)


def remove(callback: AfterRunHook) -> None:
    if callback in _registered:
        _registered.remove(callback)


def registered() -> tuple[AfterRunHook, ...]:
    return tuple(_registered)


def for_stacks(callback: Callable[[Iterable[UUID]], Awaitable[None]]) -> AfterRunHook:
    """An after-run hook that calls ``callback`` with the stacks of the run that got a copy
    (:attr:`FinishedRun.copied_stack_ids`); not called when there are none."""

    async def hook(done: FinishedRun) -> None:
        if done.copied_stack_ids:
            await callback(done.copied_stack_ids)

    return hook
