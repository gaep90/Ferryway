import { ApiError, request } from "@/api/client";
import { errorKey } from "@/lib/errors";

/** Phase 3: the automatic restore test. */
export type RestoreTestOutcome = "open" | "passed" | "failed" | "cancelled" | "not_run";

export interface RestoreTest {
  id: string;
  operation_id: string | null;
  copy_id: string | null;
  copy_time: string;
  node_id: string;
  node_name: string | null;
  requested_by: string;
  requested_by_name: string | null;
  outcome: RestoreTestOutcome;
  reason: string | null;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
  files: number | null;
  bytes: number | null;
}

export interface RestoreTestSettings {
  enabled: boolean;
  interval_days: number;
  /** The test node; null: each stack's own node. */
  node_id: string | null;
}

export interface RestoreTestState extends RestoreTestSettings {
  next_at: string | null;
  /** Why no stack can be tested now. */
  blocked: string | null;
}

export const INTERVAL_MIN = 7;
export const INTERVAL_MAX = 365;

export const OUTCOME_TONE: Record<RestoreTestOutcome, "success" | "danger" | "info" | "neutral"> = {
  open: "info",
  passed: "success",
  failed: "danger",
  cancelled: "neutral",
  not_run: "neutral",
};

type Bg = { background?: boolean };

export const restoreTestsApi = {
  list: (stackId: string, opts: Bg = {}) =>
    request<RestoreTest[]>("GET", `/stacks/${stackId}/restore-tests`, { background: opts.background }),
  start: (stackId: string) => request<RestoreTest>("POST", `/stacks/${stackId}/restore-test`),
  settings: () => request<RestoreTestState>("GET", "/settings/restore-test"),
  save: (body: RestoreTestSettings) => request<RestoreTestState>("PUT", "/settings/restore-test", { body }),
};

const ERRORS: readonly string[] = [
  "no_testable_copy",
  "node_not_connected",
  "agent_outdated",
  "destination_change_running",
  "test_open",
  "node_unknown",
  "unavailable",
];

/** Message key for an error of a restore test route. */
export function restoreTestErrorKey(err: unknown): string {
  if (err instanceof ApiError && err.code && ERRORS.includes(err.code)) return `restoreTest.errors.${err.code}`;
  return errorKey(err);
}

/** The interval as typed, or null when it is not a whole number in range. */
export function parseInterval(text: string): number | null {
  if (!/^\d{1,3}$/.test(text.trim())) return null;
  const n = Number(text.trim());
  return n >= INTERVAL_MIN && n <= INTERVAL_MAX ? n : null;
}
