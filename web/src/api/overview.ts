// The Overview (stage 12): GET /api/v1/overview, every role.
import { request } from "./client";
import type { Severity } from "./alerts";
import type { RunStatus } from "./schedules";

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

export interface Overview {
  generated_at: string;
  last_round: OverviewLastRound | null;
  stacks_total: number;
  stacks_without_recent_copy: OverviewStack[];
  stacks_unscheduled: OverviewStack[];
  nodes_total: number;
  nodes_unreachable: OverviewNode[];
  destinations: OverviewDestination[];
  alerts: { open: number; open_by_severity: Partial<Record<Severity, number>> };
  maintenance: OverviewMaintenance;
}

export const overviewApi = {
  get: (opts: { background?: boolean } = {}) => request<Overview>("GET", "/overview", { background: opts.background }),
};
