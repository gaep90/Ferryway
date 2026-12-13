import { request } from "./client";

/** Stage 9: retention, copies kept or removed, integrity checks and the maintenance window. */

export interface RetentionCounts {
  keep_last: number;
  daily: number;
  weekly: number;
  monthly: number;
  yearly: number;
}

export interface StackRetention {
  policy: RetentionCounts;
  source: "stack" | "default";
  default: RetentionCounts;
}

export interface KeepReason {
  /** keep_last, daily, weekly, monthly, yearly, most_recent, last_successful, last_with_data, pinned,
   * pre_restore, migration_pending, in_use */
  rule: string;
  period: string | null;
  /** End of the 14 days of a copy made before a restore. */
  until?: string;
}

export interface RetentionPreview {
  keep: { copy_id: string; reasons: KeepReason[] }[];
  forget: string[];
  deferred: { copy_id: string; reason: string }[];
  /** Copies the current policy keeps and this one would remove: the stack name is asked. */
  newly_forgotten: string[];
}

export interface RetentionCopy {
  id: string;
  operation_id: string | null;
  repository_id: string;
  kind: string;
  snapshot_time: string | null;
  created_at: string;
  complete: boolean;
  unreadable_count: number;
  /** ok, meta_pending, forget_pending, forgotten, missing */
  status: string;
  pinned?: boolean;
  pin_note?: string | null;
  retention_time?: string | null;
  retention_reasons?: KeepReason[];
  /** kept, to_forget, deferred, in_use (live copies only). */
  retention_state?: string | null;
  keep_until?: string | null;
  warnings?: string[];
  forgotten_at?: string | null;
}

export interface DefaultUse {
  stack_id: string;
  stack_name: string;
  would_forget: number;
}

export interface DefaultRetention {
  policy: RetentionCounts;
  stacks: DefaultUse[];
}

export interface RepositoryMaintenance {
  target: string;
  kind: "repository" | "catalog";
  repository_id: string | null;
  destination_id: string;
  destination_name: string | null;
  stack_id: string | null;
  stack_name: string | null;
  status: string | null;
  to_verify: boolean;
  check_subset_next: number;
  subsets_done: number;
  check_subsets: number;
  last_full_read_at: string | null;
  last_check_at: string | null;
  last_check_outcome: string | null;
  last_check_detail: { reason?: string | null; num_errors?: number | null; subset?: number | null; of?: number } | null;
  last_prune_at: string | null;
  last_prune_outcome: string | null;
  last_prune_detail: { reason?: string | null } | null;
  last_forget_at: string | null;
  unknown_open: number;
}

export interface UnknownSnapshot {
  id: string;
  repository_id: string;
  stack_id: string | null;
  stack_name: string | null;
  snapshot_id: string;
  snapshot_time: string | null;
  hostname: string | null;
  tags: string[];
  paths: string[];
  first_seen_at: string;
  last_seen_at: string;
  state: "open" | "acknowledged" | "removed" | "gone";
}

export interface MaintenancePass {
  id: string;
  trigger: "window" | "late" | "manual";
  state: "waiting_for_rounds" | "running" | "done" | "incomplete";
  window_at: string | null;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
  total: number;
  done: number;
  deferred: number;
  failed: number;
  skipped: number;
  merged_windows: number;
}

export interface MaintenanceState {
  window: { weekday: number; at: string; time_zone: string };
  next_window_at: string;
  current_pass: MaintenancePass | null;
  passes: MaintenancePass[];
  counts: { to_verify: number; not_checked_14d: number; prune_failed: number; unknown_copies: number };
}

export interface OperationStarted {
  operation_id: string;
}

type Bg = { background?: boolean };

export const maintenanceApi = {
  retention: (stackId: string, opts: Bg = {}) =>
    request<StackRetention>("GET", `/stacks/${stackId}/retention`, { background: opts.background }),
  preview: (stackId: string, policy: RetentionCounts | null) =>
    request<RetentionPreview>("POST", `/stacks/${stackId}/retention/preview`, {
      body: policy ? { policy } : { use_default: true },
    }),
  savePolicy: (stackId: string, policy: RetentionCounts | null, name?: string) =>
    request<StackRetention>("PUT", `/stacks/${stackId}/retention`, {
      body: { ...(policy ?? { use_default: true }), ...(name ? { name } : {}) },
    }),
  apply: (stackId: string) => request<OperationStarted>("POST", `/stacks/${stackId}/retention/apply`),
  copies: (stackId: string, includeForgotten: boolean, opts: Bg = {}) =>
    request<RetentionCopy[]>("GET", `/stacks/${stackId}/copies`, {
      query: { include_forgotten: includeForgotten ? "true" : undefined, limit: 500 },
      background: opts.background,
    }),
  pin: (copyId: string, note: string) => request<unknown>("POST", `/copies/${copyId}/pin`, { body: { note: note || null } }),
  unpin: (copyId: string) => request<unknown>("POST", `/copies/${copyId}/unpin`),
  deleteCopy: (copyId: string, name: string, totp: string) =>
    request<OperationStarted>("DELETE", `/copies/${copyId}`, { body: { name }, totp }),
  defaultRetention: () => request<DefaultRetention>("GET", "/retention/default"),
  previewDefault: (policy: RetentionCounts) =>
    request<DefaultRetention>("POST", "/retention/default/preview", { body: { policy } }),
  saveDefault: (policy: RetentionCounts) => request<DefaultRetention>("PUT", "/retention/default", { body: policy }),
  repositories: (opts: Bg = {}) =>
    request<RepositoryMaintenance[]>("GET", "/maintenance/repositories", { background: opts.background }),
  check: (repositoryId: string, readAll: boolean) =>
    request<OperationStarted>("POST", `/repositories/${repositoryId}/check`, { body: { read_all: readAll } }),
  prune: (repositoryId: string, force = false, name?: string) =>
    request<OperationStarted>("POST", `/repositories/${repositoryId}/prune`, {
      body: { force, ...(name ? { name } : {}) },
    }),
  unknown: (repositoryId?: string) =>
    request<UnknownSnapshot[]>("GET", "/unknown-snapshots", { query: { repository_id: repositoryId } }),
  acknowledge: (id: string) => request<UnknownSnapshot>("POST", `/unknown-snapshots/${id}/acknowledge`),
  deleteUnknown: (id: string, name: string, totp: string) =>
    request<OperationStarted>("DELETE", `/unknown-snapshots/${id}`, { body: { name }, totp }),
  state: (opts: Bg = {}) => request<MaintenanceState>("GET", "/maintenance", { background: opts.background }),
  saveWindow: (weekday: number, at: string) =>
    request<MaintenanceState>("PUT", "/maintenance/window", { body: { weekday, at } }),
  runNow: () => request<{ pass_id: string }>("POST", "/maintenance/run"),
};
