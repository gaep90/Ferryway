"""After-run hook registry of the backup rounds (stage 8 design: ``schedule.hooks.after_run``).

Hooks registered here run after every closed run, in registration order, before the hooks
registered on the service (``ScheduleService.after_run``, where the lifespan puts the stage 11
catalog copy). So stage 9 registers ``retention.after_round`` here and its ``forget`` runs
before the catalog copy, which then reflects the forgotten copies. A hook receives a
:class:`~ferryway_central.schedule.finish.FinishedRun`; one that fails is logged and does not
stop the next. A lifespan that registers a hook removes it at shutdown (:func:`remove`), so a
second application in the same process (tests) does not inherit it.
"""

from ferryway_central.schedule.finish import AfterRunHook

_registered: list[AfterRunHook] = []


def after_run(callback: AfterRunHook) -> None:
    _registered.append(callback)


def remove(callback: AfterRunHook) -> None:
    if callback in _registered:
        _registered.remove(callback)


def registered() -> tuple[AfterRunHook, ...]:
    return tuple(_registered)
