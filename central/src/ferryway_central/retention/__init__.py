"""Retention: which catalog copies of a stack to keep and which to forget."""

from ferryway_central.retention.policy import (
    MAX_COUNT,
    PRE_RESTORE_KEEP,
    REGULAR_KINDS,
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
    "MAX_COUNT",
    "PRE_RESTORE_KEEP",
    "REGULAR_KINDS",
    "CopyKind",
    "CopyRecord",
    "KeepReason",
    "KeptCopy",
    "RetentionPlan",
    "RetentionPolicy",
    "Rule",
    "plan_retention",
]
