// The Overview (stage 12): GET /api/v1/overview, every role.
import { request } from "./client";
import type { Severity } from "./alerts";
import type { RunStatus } from "./schedules";
import type { StackKind } from "./types";
import type { HealthState } from "@/lib/stacks";

export interface OverviewLastRound {
  /** The run (/schedule-runs/:id). */
  id: string;
  schedule_id: string;
  /** The round was removed since: its page is gone, the run's page stays. */
  schedule_deleted: boolean;
  /** The round's name. */
  name: string;
  status: RunStatus;
  reason: string | null;
  trigger: "scheduled" | "manual";
  planned_at: string;
  started_at: string | null;
  finished_at: string | null;
  succeeded: number;
  failed: number;
  skipped: number;
  cancelled: number;
  unknown: number;
}

export interface OverviewStack {
  id: string;
  name: string;
  node_id: string;
  node: string;
  /** Null: no complete copy yet. */
  last_complete_copy_at: string | null;
  last_planned_run_at: string | null;
}

/** What happened to a backup of a stack. */
export interface StackEvent {
  at: string;
  outcome: "succeeded" | "incomplete" | "failed" | "skipped" | "cancelled" | "unknown";
  /** The round's name; null for a backup started by hand. */
  round: string | null;
  reason: string | null;
  operation_id: string | null;
}

export interface StackRow extends OverviewStack {
  kind: StackKind;
  health: HealthState;
  /** In at least one enabled round. */
  scheduled: boolean;
  without_recent_copy: boolean;
  last_copy_bytes: number | null;
  next_run_at: string | null;
  /** The last 28 days, oldest first. */
  history: StackEvent[];
}

export interface OverviewNextRound {
  /** The round (/schedules/:id). */
  id: string;
  name: string;
  at: string;
  stacks: number;
}

export interface OverviewNode {
  id: string;
  name: string;
  /** Last time the node was heard from; null when it never connected. */
  since: string | null;
}

export interface OverviewDestination {
  id: string;
  name: string;
  kind: string;
  enabled: boolean;
  status: string;
  used_bytes: number | null;
  free_bytes: number | null;
  total_bytes: number | null;
  /** When the space was measured; null: not reported. */
  space_at: string | null;
}

export interface OverviewMaintenance {
  to_verify: number;
  not_checked_14d: number;
  prune_failed: number;
  unknown_copies: number;
}

/** Phase 2: one open migration on the Overview card. */
export interface OverviewMigration {
  id: string;
  stack_id: string;
  stack_name: string;
  from_node_name: string | null;
  to_node_name: string | null;
  state: string;
  since: string | null;
  waiting_days: number | null;
  percent: number | null;
}

export interface Overview {
  generated_at: string;
  last_round: OverviewLastRound | null;
  next_rounds: OverviewNextRound[];
  stacks_total: number;
  stacks: StackRow[];
  stacks_without_recent_copy: OverviewStack[];
  stacks_unscheduled: OverviewStack[];
  nodes_total: number;
  nodes_unreachable: OverviewNode[];
  destinations: OverviewDestination[];
  alerts: { open: number; open_by_severity: Partial<Record<Severity, number>> };
  maintenance: OverviewMaintenance;
  /** Phase 2: open migrations; absent from a central without migrations. */
  migrations?: { pending: OverviewMigration[]; running: OverviewMigration[]; attention: OverviewMigration[] };
}

export const overviewApi = {
  get: (opts: { background?: boolean } = {}) => request<Overview>("GET", "/overview", { background: opts.background }),
};
