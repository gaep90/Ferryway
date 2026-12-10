"""Retention: which catalog copies of a stack to keep and which to forget."""

from ferryway_central.retention.policy import (
    PRE_RESTORE_KEEP,
    CopyKind,
    CopyRecord,
    KeepReason,
    KeptCopy,
    RetentionPlan,
    RetentionPolicy,
    Rule,
    plan_retention,
)

__all__ = [
    "PRE_RESTORE_KEEP",
    "CopyKind",
    "CopyRecord",
    "KeepReason",
    "KeptCopy",
    "RetentionPlan",
    "RetentionPolicy",
    "Rule",
    "plan_retention",
]
