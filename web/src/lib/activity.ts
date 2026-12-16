import { Ban, CircleCheck, CircleHelp, CircleX, Clock, LoaderCircle, Send, SkipForward } from "@lucide/vue";
import type { Component } from "vue";
import { ApiError } from "@/api/client";
import type { ActivityState, ActivityStepState } from "@/api/types";
import { type ErrorContext, errorKey } from "@/lib/errors";
import { MIGRATION_CHILD_TYPES } from "@/lib/migrations";

/** Activity list refresh (design: every 5 s, as a background request). */
export const ACTIVITY_POLL_MS = 5000;
/** Operation page refresh and live log (design: every 2 s). */
export const OPERATION_POLL_MS = 2000;
/** Stack page backup panel refresh. */
export const BACKUP_POLL_MS = 10000;

export const ACTIVITY_STATES: ActivityState[] = [
  "waiting",
  "sent",
  "running",
  "succeeded",
  "failed",
  "cancelled",
  "skipped",
  "unknown",
];

/** Operation types the Activity page filters on and names (stored values); any other type is
 * shown as its code. */
export const KNOWN_TYPES = [
  "backup",
  "inventory",
  "definition.read",
  "restore",
  "maintenance",
  "forget",
  "prune",
  "check",
  "destination.change",
  // Phase 2: the four stretches of a migration (parent operations).
  "migration.precopy",
  "migration.switch",
  "migration.return",
  "migration.cleanup",
] as const;

/** Operations the central runs itself (stage 9): no node, shown as "central". */
const MAINTENANCE_TYPES = ["maintenance", "forget", "prune", "check"];

/** Operations a restore (stage 10) runs on the nodes, named like on its progress page. */
const RESTORE_CHILD_TYPES = [
  "restore.volume.create",
  "restore.network.create",
  "restore.data",
  "restore.data.check",
  "restore.images.check",
  "restore.stack.recreate",
  "restore.stack.check",
  "stack.stop",
  "stack.start",
];

/** Catalogue key of an operation type, or null for a type without a name. */
export function typeKey(type: string): string | null {
  if (MAINTENANCE_TYPES.includes(type)) return `maintenance.activity.types.${type}`;
  if (type === "restore") return "restore.activityType";
  if (RESTORE_CHILD_TYPES.includes(type)) return `restore.childTypes.${type.replaceAll(".", "_")}`;
  // Phase 2: operations a migration sends to the nodes.
  if ((MIGRATION_CHILD_TYPES as readonly string[]).includes(type)) return `migration.childTypes.${type.replaceAll(".", "_")}`;
  return (KNOWN_TYPES as readonly string[]).includes(type) ? `activity.types.${type.replace(".", "_")}` : null;
}

export const STEP_NAMES = [
  "prepare",
  "stop",
  "copy",
  "verify",
  "switch",
  "start",
  "health",
  "metadata",
  "cleanup",
  "close",
] as const;

export function isActive(state: ActivityState): boolean {
  return state === "waiting" || state === "sent" || state === "running" || state === "unknown";
}

export type Tone = "neutral" | "success" | "warning" | "danger" | "info";

/** State shown as text and icon (never by colour alone). */
export function stateLook(state: ActivityState | ActivityStepState | string): { tone: Tone; icon: Component } {
  switch (state) {
    case "succeeded":
    case "done":
      return { tone: "success", icon: CircleCheck };
    case "failed":
      return { tone: "danger", icon: CircleX };
    case "unknown":
      return { tone: "warning", icon: CircleHelp };
    case "running":
      return { tone: "info", icon: LoaderCircle };
    case "sent":
      return { tone: "info", icon: Send };
    case "cancelled":
      return { tone: "neutral", icon: Ban };
    case "skipped":
      return { tone: "neutral", icon: SkipForward };
    default:
      return { tone: "neutral", icon: Clock };
  }
}

/** Failure reasons with their own explanation (codes from the central and the agent). */
export const KNOWN_REASONS = [
  "no_destination",
  "destination_unreachable",
  "destination_full",
  "destination_disabled",
  "destination_changed",
  "repository_missing",
  "repository_password",
  "repository_busy",
  "repository_not_ready",
  "grant_mismatch",
  "inventory_failed",
  "definition_missing",
  "nothing_to_copy",
  "unsafe_path",
  "stack_missing",
  "node_revoked",
  "queue_expired",
  "closed_by_admin",
  "cancelled",
  "agent_outdated",
  "expired",
  "invalid",
  "preflight_repo_missing",
  "preflight_locked",
  "preflight_password",
  "preflight_unreachable",
  "preflight_parent",
  "preflight_failed",
  "stack_changed",
  "journal",
  "stop",
  "copy",
  "repository_unreachable",
  "downtime_limit",
  "restart_unhealthy",
  "interrupted",
  "service_container",
  "stack_deleted",
  "stack_moved",
  "round_inactive",
  "recovery_hold",
  "node_not_connected",
  "timed_out",
  "failed",
  "rejected",
  "unavailable",
  "not_ready",
  "restic_failed",
  "repository_locked",
  // Destination change (owner decision of 11 Dec).
  "source_missing",
  "source_password_mismatch",
  "source_unreachable",
  "source_snapshot_missing",
  "target_missing",
  "target_password_mismatch",
  "target_unreachable",
  "target_mismatch",
  "target_init_failed",
  "copy_failed",
  "copy_timeout",
  "mapping_incomplete",
  "verify_failed",
  "snapshot_conflict",
  "internal_error",
] as const;
export type KnownReason = (typeof KNOWN_REASONS)[number];

export function isKnownReason(code: string | null | undefined): code is KnownReason {
  return !!code && (KNOWN_REASONS as readonly string[]).includes(code);
}

/** Step messages the central writes as codes ("<code>" or "<code>:<number>"). */
export const STEP_MESSAGES = [
  "central_checks",
  "node_busy",
  "definition_read_failed",
  "metadata_retry",
  "data_snapshot_mismatch",
  "definition_only",
  // Destination change (owner decision of 11 Dec).
  "copies_to_move",
  "snapshots_copied",
  "snapshots_verified",
  "copies_moved",
  "copies_kept",
  "old_copies_removed",
  "old_copies_forgotten",
  "old_copies_left",
  // Copies left on an old destination, deleted by hand (owner decision of 15 Dec).
  "old_copies_deleted",
  "old_copies_refused",
  "old_copies_space_later",
  "old_copies_space_after_check",
] as const;
export type StepMessage = (typeof STEP_MESSAGES)[number];

export type StepText =
  | { kind: "step"; key: StepMessage; value: string }
  | { kind: "reason"; key: KnownReason; value: string }
  | { kind: "text"; text: string };

/**
 * How to show one step message: the central's own messages and failure reasons are codes,
 * "<code>" or "<code>:<value>" (a version, a folder), translated; anything else is a node's
 * detail, shown as it came. Several messages may be joined with "; ".
 */
export function stepTexts(message: string | null | undefined): StepText[] {
  if (!message) return [];
  return message.split("; ").map((part): StepText => {
    const m = /^([a-z_]+)(?::(\S.*))?$/.exec(part);
    if (m) {
      const code = m[1] as string;
      const value = m[2] ?? "";
      if ((STEP_MESSAGES as readonly string[]).includes(code)) {
        return { kind: "step", key: code as StepMessage, value };
      }
      if (isKnownReason(code)) return { kind: "reason", key: code, value };
    }
    return { kind: "text", text: part };
  });
}

/** Error codes of the backup and operation routes, with their own message. */
const BACKUP_CODES = [
  "no_destination",
  "backup_already_queued",
  "node_revoked",
  "stack_missing",
  "not_cancellable",
  "not_unknown",
  "finished",
  "outcome_unknown",
  "unavailable",
] as const;

/** Message key of an error from a backup or operation route; other codes use `errorKey`. */
export function backupErrorKey(err: unknown, context: ErrorContext = "generic"): string {
  if (err instanceof ApiError && err.code && (BACKUP_CODES as readonly string[]).includes(err.code)) {
    return `backup.errors.${err.code}`;
  }
  if (err instanceof ApiError && err.code === "name_mismatch") return "activity.close.mismatchError";
  return errorKey(err, context);
}

/** Seconds as "1 h 05 min" / "3 min 20 s" / "12 s" (short, for tables). */
export function shortDuration(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds)) return "";
  const s = Math.max(0, Math.round(seconds));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const r = s % 60;
  if (h > 0) return `${h} h ${String(m).padStart(2, "0")} min`;
  if (m > 0) return `${m} min ${String(r).padStart(2, "0")} s`;
  return `${r} s`;
}
