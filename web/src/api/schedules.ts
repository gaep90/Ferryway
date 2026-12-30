// Backup rounds (stage 8): /api/v1/schedules and /api/v1/schedule-runs.
// Ping URLs are write-only: the central answers a "set" flag and scheme://host[:port] only.
import { request } from "./client";

export type RunStatus = "running" | "succeeded" | "partial" | "failed" | "cancelled" | "skipped";
export type ItemState =
  | "pending"
  | "handing_over"
  | "queued"
  | "running"
  | "succeeded"
  | "failed"
  | "skipped"
  | "cancelled"
  | "unknown";
export type LaneState = "waiting" | "active" | "done" | "skipped";
export type PingStatus = "none" | "pending" | "sent" | "failed" | "expired";

export interface LastRun {
  id: string;
  status: RunStatus;
  trigger: "scheduled" | "manual";
  planned_at: string;
  finished_at: string | null;
}

export interface ScheduleSummary {
  id: string;
  name: string;
  enabled: boolean;
  time: string;
  weekdays: number[];
  time_zone: string;
  item_count: number;
  /** Set when the schedule covers a whole node. */
  node_id?: string | null;
  node_name?: string | null;
  /** Set when every copy goes to one destination instead of the one of each stack. */
  destination_id?: string | null;
  destination_name?: string | null;
  next_run_at: string | null;
  next_run_local: string | null;
  last_run: LastRun | null;
  ping_success_set: boolean;
  ping_success_hint: string | null;
  ping_failure_set: boolean;
  ping_failure_hint: string | null;
  created_at: string;
  updated_at: string;
}

export interface ScheduleItem {
  position: number;
  stack_id: string;
  stack_name: string;
  stack_kind: string;
  stack_status: string;
  node_id: string;
  node_name: string | null;
}

export interface PreviewRun {
  at: string;
  local: string;
  shifted: boolean;
  repeated: boolean;
}

export interface ScheduleWarning {
  code: "same_time_overlap" | "no_destination" | "node_not_connected" | "stack_missing" | "more_nodes_than_cap" | string;
  stack_id?: string | null;
  stack_name?: string | null;
  node_id?: string | null;
  node_name?: string | null;
  other_schedule_id?: string | null;
  other_schedule_name?: string | null;
  count?: number | null;
  cap?: number | null;
}

export interface ScheduleDetail extends ScheduleSummary {
  items: ScheduleItem[];
  excluded?: { stack_id: string; stack_name: string; reason: "chosen" | "confirm" }[];
  next_runs: PreviewRun[];
  warnings: ScheduleWarning[];
}

/** A stack a schedule can hold. */
export interface Candidate {
  stack_id: string;
  stack_name: string;
  node_id: string;
  node_name: string;
  destination_id: string | null;
  destination_name: string | null;
  /** Stopping it cuts other things off. */
  critical: "portainer" | "proxy" | null;
}

export interface ScopeInput {
  stack_ids: string[];
  node_id: string | null;
  destination_id: string | null;
  excluded_stack_ids: string[];
  confirmed_stack_ids: string[];
}

export interface ScheduleInput extends ScopeInput {
  name: string;
  time: string;
  weekdays: number[];
  time_zone?: string | null;
  enabled: boolean;
  ping_success_url?: string | null;
  ping_failure_url?: string | null;
}

/** Omitted keeps a value; for the ping URLs `null` removes the stored one. */
export type SchedulePatch = Partial<Omit<ScheduleInput, keyof ScopeInput>>;

export interface ScheduleRun {
  id: string;
  schedule_id: string;
  schedule_name: string;
  trigger: "scheduled" | "manual";
  planned_at: string;
  planned_local: string | null;
  time_zone: string;
  started_at: string | null;
  finished_at: string | null;
  duration_s: number | null;
  status: RunStatus;
  reason: string | null;
  requested_by: string;
  requested_by_name: string | null;
  succeeded: number;
  failed: number;
  skipped: number;
  cancelled: number;
  unknown: number;
  ping_kind: "success" | "failure" | null;
  ping_status: PingStatus;
  ping_error: string | null;
  ping_attempts: number;
  ping_at: string | null;
  cancel_requested_at: string | null;
  interrupted_at: string | null;
}

export interface RunLane {
  id: string;
  node_id: string;
  node_name: string;
  position: number;
  state: LaneState;
  started_at: string | null;
  finished_at: string | null;
}

export interface RunItem {
  id: string;
  lane_id: string | null;
  position: number;
  stack_id: string | null;
  stack_name: string;
  state: ItemState;
  reason: string | null;
  operation_id: string | null;
  first_operation_id: string | null;
  handed_over_at: string | null;
  started_at: string | null;
  finished_at: string | null;
  duration_s: number | null;
  downtime_s: number | null;
  complete: boolean | null;
  late: boolean;
}

export interface ScheduleRunDetail extends ScheduleRun {
  lanes: RunLane[];
  items: RunItem[];
}

export interface ScheduleSettings {
  max_parallel_nodes: number;
  queue_wait_minutes: number;
  installation_time_zone: string;
}

export interface StackSchedule {
  id: string;
  name: string;
  enabled: boolean;
  time: string;
  weekdays: number[];
  time_zone: string;
  position: number;
  next_run_at: string | null;
  next_run_local: string | null;
}

type Bg = { background?: boolean };
const enc = encodeURIComponent;

export const schedulesApi = {
  list: (opts: Bg = {}) => request<ScheduleSummary[]>("GET", "/schedules", { background: opts.background }),
  get: (id: string, opts: Bg = {}) => request<ScheduleDetail>("GET", `/schedules/${enc(id)}`, { background: opts.background }),
  create: (body: ScheduleInput) => request<ScheduleDetail>("POST", "/schedules", { body }),
  update: (id: string, body: SchedulePatch) => request<ScheduleDetail>("PATCH", `/schedules/${enc(id)}`, { body }),
  setItems: (id: string, body: ScopeInput) => request<ScheduleDetail>("PUT", `/schedules/${enc(id)}/items`, { body }),
  candidates: () => request<Candidate[]>("GET", "/schedules/candidates"),
  remove: (id: string, name: string) => request<{ id: string; name: string }>("DELETE", `/schedules/${enc(id)}`, { body: { name } }),
  /** Next runs for the editor. Repeated `weekdays` parameters, as FastAPI reads a list. */
  preview: (time: string, weekdays: number[], timeZone: string | null) => {
    const params = new URLSearchParams({ time });
    for (const day of weekdays) params.append("weekdays", String(day));
    if (timeZone) params.set("time_zone", timeZone);
    return request<PreviewRun[]>("GET", `/schedules/preview?${params.toString()}`);
  },
  runNow: (id: string) => request<{ run_id: string }>("POST", `/schedules/${enc(id)}/run`),
  runs: (id: string, opts: Bg & { before?: string; limit?: number } = {}) =>
    request<ScheduleRun[]>("GET", `/schedules/${enc(id)}/runs`, {
      background: opts.background,
      query: { before: opts.before, limit: opts.limit },
    }),
  allRuns: (opts: Bg & { limit?: number } = {}) =>
    request<ScheduleRun[]>("GET", "/schedule-runs", { background: opts.background, query: { limit: opts.limit } }),
  run: (runId: string, opts: Bg = {}) =>
    request<ScheduleRunDetail>("GET", `/schedule-runs/${enc(runId)}`, { background: opts.background }),
  cancelRun: (runId: string) => request<{ id: string }>("POST", `/schedule-runs/${enc(runId)}/cancel`),
  settings: () => request<ScheduleSettings>("GET", "/schedules/settings"),
  saveSettings: (body: Partial<Omit<ScheduleSettings, "installation_time_zone">>) =>
    request<ScheduleSettings>("PATCH", "/schedules/settings", { body }),
  ofStack: (stackId: string, opts: Bg = {}) =>
    request<StackSchedule[]>("GET", `/stacks/${enc(stackId)}/schedules`, { background: opts.background }),
};
