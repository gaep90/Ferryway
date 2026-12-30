import { Ban, CircleCheck, CircleHelp, CircleX, Clock, LoaderCircle, Send, SkipForward } from "@lucide/vue";
import type { Component } from "vue";
import { ApiError } from "@/api/client";
import type { ActivityState, ActivityStepState } from "@/api/types";
import { type ErrorContext, errorKey } from "@/lib/errors";
import { isMaintenanceType, reasonCodeKey } from "@/lib/maintenance";
import { MIGRATION_CHILD_TYPES, MIGRATION_PARENT_TYPES } from "@/lib/migrations";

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
  "portainer.backup",
  "restore.test",
  "copy.second",
  "agent.update",
  // Phase 2: the four stretches of a migration (parent operations).
  "migration.precopy",
  "migration.switch",
  "migration.return",
  "migration.cleanup",
] as const;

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
  if (isMaintenanceType(type)) return `maintenance.activity.types.${type}`;
  if (type === "restore") return "restore.activityType";
  if (RESTORE_CHILD_TYPES.includes(type)) return `restore.childTypes.${type.replaceAll(".", "_")}`;
  // Phase 2: operations a migration sends to the nodes.
  if ((MIGRATION_CHILD_TYPES as readonly string[]).includes(type)) return `migration.childTypes.${type.replaceAll(".", "_")}`;
  return (KNOWN_TYPES as readonly string[]).includes(type) ? `activity.types.${type.replace(".", "_")}` : null;
}

export const STEP_NAMES = [
  "prepare",
  "hot",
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
  "hot_pass",
  "stack_changed",
  "journal",
  "stop",
  "copy",
  "repository_unreachable",
  "downtime_limit",
  "downtime_expected",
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
  // Found by the codes.json check (P18).
  "definition_conflict",
  "inventory_incomplete",
  "inventory_invalid",
  "node_busy",
  "node_disconnected",
  "plan_invalid",
  "migration_in_progress",
  "recheck",
  "restore_in_progress",
  // Child operations of a restore: why the central did not send one, or lost its outcome.
  "central_restarted",
  "claim_closed",
  "origin_moved",
  "outcome_lost",
  "parent_not_running",
] as const;
export type KnownReason = (typeof KNOWN_REASONS)[number];

export function isKnownReason(code: string | null | undefined): code is KnownReason {
  return !!code && (KNOWN_REASONS as readonly string[]).includes(code);
}

function reasonGroup(type: string | null | undefined, code: string): string | null {
  if (type === "restore") return "restore.failures";
  if (type === "portainer.backup") return "alerts.portainerBackupReasons";
  if (type === "restore.test") return "alerts.restoreTestReasons";
  if (type === "copy.second") return "alerts.secondCopyReasons";
  if (type === "agent.update") return "alerts.agentUpdateReasons";
  if (type === "stack.stop" || type === "stack.start") return "activity.stackReasons";
  // The refusals explain a check; its own "cancelled" and the codes without a reason do not fit.
  if (type?.startsWith("restore.") && !["cancelled", "unknown", "unspecified"].includes(code)) return "restore.refusals";
  return null;
}

/**
 * Message key of an operation's failure reason, or null when the code has no text (shown as it
 * came). `te` tells whether a key exists in the current catalog.
 */
export function operationReasonKey(type: string | null | undefined, code: string, te: (key: string) => boolean): string | null {
  // A destination change has its own text for some shared codes (and codes of its own).
  if (type === "destination.change" && te(`activity.changeReasons.${code}`)) return `activity.changeReasons.${code}`;
  // So do a restore, its operations on the node and the stops and starts of a stack: the shared
  // texts speak of a backup ("the stack was started again").
  const group = reasonGroup(type, code);
  if (group && te(`${group}.${code}`)) return `${group}.${code}`;
  const maintenanceKey = reasonCodeKey(code);
  if (maintenanceKey && !isKnownReason(code)) return maintenanceKey;
  return isKnownReason(code) ? `activity.reasons.${code}` : null;
}

/** Message key of a step's name, or null when the name has no text (shown as it came). */
export function stepNameKey(type: string | null | undefined, name: string, te: (key: string) => boolean): string | null {
  if (isMaintenanceType(name)) return `maintenance.activity.types.${name}`;
  // A restore parent (stage 10) has its own steps, named as on its progress page.
  if (type === "restore" && te(`restore.steps.${name}`)) return `restore.steps.${name}`;
  // A migration stretch (phase 2) names its steps as on the migration page.
  if ((MIGRATION_PARENT_TYPES as readonly string[]).includes(type ?? "") && te(`migration.stepNames.${name}`)) return `migration.stepNames.${name}`;
  return (STEP_NAMES as readonly string[]).includes(name) ? `activity.steps.names.${name}` : null;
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
  // Second destination (phase 3).
  "copies_to_copy",
  "copies_copied",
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
  "restore_in_progress",
] as const;

/** Message key of an error from a backup or operation route; other codes use `errorKey`. */
export function backupErrorKey(err: unknown, context: ErrorContext = "generic"): string {
  if (err instanceof ApiError && err.code && (BACKUP_CODES as readonly string[]).includes(err.code)) {
    return `backup.errors.${err.code}`;
  }
  if (err instanceof ApiError && err.code === "name_mismatch") return "activity.close.mismatchError";
  return errorKey(err, context);
}

/** Warnings of a backup result (codes of the central and the agent). */
export const BACKUP_WARNINGS = [
  "copy_incomplete",
  "copy_outcome_unknown",
  "dependency_cycle",
  "invalid_snapshot_id",
  "restart_unhealthy",
  "snapshot_not_verified",
  "snapshot_reused",
] as const;

/**
 * Message of one backup warning, "<code>" or "<code>:<names>"; an unknown one is named by its
 * code in a sentence, never shown alone.
 */
export function backupWarning(warning: string): { key: string; params: { names: string; code: string } } {
  const at = warning.indexOf(":");
  const code = at < 0 ? warning : warning.slice(0, at);
  const names = at < 0 ? "" : warning.slice(at + 1).split(",").join(", ");
  const known = (BACKUP_WARNINGS as readonly string[]).includes(code);
  return { key: `activity.result.warningTexts.${known ? code : "other"}`, params: { names, code: warning } };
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
