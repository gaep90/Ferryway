import { ApiError } from "@/api/client";
import type { KeepReason, RetentionCounts } from "@/api/maintenance";
import { errorKey } from "@/lib/errors";

/** Stage 9 helpers: retention counts, reason labels, error messages. */

export const COUNT_FIELDS = ["keep_last", "daily", "weekly", "monthly", "yearly"] as const;
export type CountField = (typeof COUNT_FIELDS)[number];
export const MAX_COUNT = 1000;
export const MAINTENANCE_POLL_MS = 15000;

/** Form values (text inputs) to counts; null when a value is not a whole number from 0 to 1000
 * or when every count is 0. */
export function parseCounts(form: Record<CountField, string>): RetentionCounts | null {
  const out: Partial<RetentionCounts> = {};
  for (const field of COUNT_FIELDS) {
    const raw = form[field].trim();
    if (!/^\d{1,4}$/.test(raw)) return null;
    const value = Number(raw);
    if (value > MAX_COUNT) return null;
    out[field] = value;
  }
  const counts = out as RetentionCounts;
  return COUNT_FIELDS.some((f) => counts[f] > 0) ? counts : null;
}

export function countsForm(counts: RetentionCounts): Record<CountField, string> {
  return Object.fromEntries(COUNT_FIELDS.map((f) => [f, String(counts[f])])) as Record<CountField, string>;
}

/** Keep rules of the central (retention.Rule, plus in_use) and their catalogue keys. */
const REASON_KEYS: Record<string, string> = {
  keep_last: "keepLast",
  daily: "daily",
  weekly: "weekly",
  monthly: "monthly",
  yearly: "yearly",
  most_recent: "mostRecent",
  last_successful: "lastSuccessful",
  last_with_data: "lastWithData",
  pinned: "pinned",
  pre_restore: "preRestore",
  migration_pending: "migrationPending",
  in_use: "inUse",
};

/** Catalogue key and parameters of a keep reason ("daily 2026-12-10", "pinned"...). */
export function reasonMessage(reason: KeepReason): { key: string; params: Record<string, string> } {
  return {
    key: `maintenance.reasons.${REASON_KEYS[reason.rule] ?? "other"}`,
    params: { period: reason.period ?? "", until: reason.until ?? "" },
  };
}

/** Codes of the stage 9 API with a message of their own. */
const CODES: Record<string, string> = {
  retention_invalid: "maintenance.errors.retentionInvalid",
  typed_name_required: "maintenance.errors.typedNameRequired",
  name_mismatch: "maintenance.errors.nameMismatch",
  copy_pinned: "maintenance.errors.copyPinned",
  copy_protected: "maintenance.errors.copyProtected",
  copy_in_use: "maintenance.errors.copyInUse",
  copy_gone: "maintenance.errors.copyGone",
  copy_meta_pending: "maintenance.errors.copyMetaPending",
  no_repository: "maintenance.errors.noRepository",
  repository_to_verify: "maintenance.errors.repositoryToVerify",
  repository_not_ready: "maintenance.errors.repositoryNotReady",
  snapshot_gone: "maintenance.errors.snapshotGone",
  pass_running: "maintenance.errors.passRunning",
  unavailable: "maintenance.errors.unavailable",
};

export function maintenanceErrorKey(err: unknown): string {
  if (err instanceof ApiError && err.code && CODES[err.code]) return CODES[err.code]!;
  return errorKey(err);
}

/** Outcome codes of checks, prunes and passes that have a label. */
export const CHECK_OUTCOMES = ["passed", "errors", "not_run"] as const;
export const PRUNE_OUTCOMES = ["done", "failed", "skipped"] as const;
export const REASON_CODES = [
  "forget_failed",
  "copy_meta_pending",
  "copy_protected",
  "copy_pinned",
  "copy_in_use",
  "copy_gone",
  "clock_behind",
  "not_found",
  "internal_error",
  "central_restarted",
  "check_errors",
  "check_aborted",
  "repository_missing",
  "password_mismatch",
  "locked",
  "timeout",
  "unreachable",
  "busy",
  "outcome_unknown",
  "deadline",
  "destination_disabled",
  "destination_failing",
  "check_failed",
  "missing",
  "prune_failed",
  "interrupted",
  "recovery_hold",
  "current_destination",
] as const;

export function reasonCodeKey(code: string | null | undefined): string | null {
  if (!code) return null;
  return (REASON_CODES as readonly string[]).includes(code) ? `maintenance.codes.${code}` : null;
}

/** Operation types (and window job steps) the central runs itself. */
export const MAINTENANCE_TYPES = ["maintenance", "forget", "prune", "check"] as const;

export function isMaintenanceType(name: string): boolean {
  return (MAINTENANCE_TYPES as readonly string[]).includes(name);
}

/** Weekday numbers of the window (Monday is 0) in display order. */
export const WEEKDAYS = [0, 1, 2, 3, 4, 5, 6] as const;
