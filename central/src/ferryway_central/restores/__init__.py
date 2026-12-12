"""Restore orchestration on the central (stage 10, docs/dev/stage10-central-design.md): plans
and preflight checks, the ``restore`` parent operation and its child operations on the
agents, the three modes, the identity move of a stack to another node, stack key claims.

- :mod:`.model`: types, steps, codes and timeouts.
- :mod:`.alerting`: alert hooks (stage 7 adapter goes in ``Runtime.restore_alerts``).
- :mod:`.plan`: items, names, recreate route, definition reading (pure helpers).
- :mod:`.children`: life cycle of the child operations on the agent channel.
- :mod:`.service`: :class:`~.service.RestoreService`, plans, preflight, the parent's steps.
- :mod:`.claims`: inventory processing of claimed keys (remnants, reservations).
"""
