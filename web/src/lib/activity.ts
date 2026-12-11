import { Ban, CircleCheck, CircleHelp, CircleX, Clock, LoaderCircle, Send, SkipForward } from "@lucide/vue";
import type { Component } from "vue";
import { ApiError } from "@/api/client";
import type { ActivityState, ActivityStepState } from "@/api/types";
import { type ErrorContext, errorKey } from "@/lib/errors";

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

/** Operation types the Activity page names (stored values); any other type is shown as its code. */
export const KNOWN_TYPES = ["backup", "inventory", "definition.read"] as const;

/** Catalogue key of an operation type, or null for a type without a name. */
export function typeKey(type: string): string | null {
  return (KNOWN_TYPES as readonly string[]).includes(type) ? `activity.types.${type.replace(".", "_")}` : null;
}

export const STEP_NAMES = ["prepare", "stop", "copy", "start", "health", "metadata", "close"] as const;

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
] as const;
export type KnownReason = (typeof KNOWN_REASONS)[number];

export function isKnownReason(code: string | null | undefined): code is KnownReason {
  return !!code && (KNOWN_REASONS as readonly string[]).includes(code);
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
