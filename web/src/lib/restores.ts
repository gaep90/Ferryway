// Stage 10: restore plans, checks and runs (`/api/v1/restores`). Self-contained: types, API
// calls and the pure helpers of the wizard and the progress page.
import { ApiError, request } from "@/api/client";
import { isKnownReason } from "@/lib/activity";
import { codeKey } from "@/lib/errors";
import type { GitUpdates } from "@/lib/migrations";

export type RestoreMode = "in_place" | "new_volumes" | "full_stack";
export type CheckLevel = "red" | "yellow" | "green";

export interface RestoreCheck {
  id: string;
  level: CheckLevel;
  /** i18n key (`restore.checks.*`). */
  key: string;
  params: Record<string, unknown>;
}

/** A check row already turned into text: the generalised `CheckList` (migration pages). */
export interface CheckRowView {
  id: string;
  level: CheckLevel;
  text: string;
  /** Shown with a "changed" mark (text, not colour only). */
  changed?: boolean;
  /** Label of the accept tick of a yellow row; the list's accept label otherwise. */
  acceptLabel?: string;
}

export interface RestoreItem {
  kind: "volume" | "bind" | "bind_to_volume" | "network_volume";
  source: string;
  target: string;
  selected: boolean;
  create: boolean;
  recreate_only?: boolean;
  size?: number | null;
}

export interface RestoreStep {
  name: string;
  state: string;
  started_at: string | null;
  finished_at: string | null;
  message: string | null;
}

export interface RestoreChild {
  id: string;
  type: string;
  state: string;
  node_id: string;
  failure_reason: string | null;
  progress: { step?: string; percent?: number } | null;
}

export interface RestoreDetail {
  id: string;
  state: "draft" | "checking" | "ready" | "started" | "discarded";
  run_state: string | null;
  mode: RestoreMode;
  stack_id: string;
  stack_name: string | null;
  copy_id: string | null;
  copy_time: string | null;
  source_node_id: string | null;
  target_node_id: string;
  target_node_name: string | null;
  operation_id: string | null;
  created_at: string;
  items: RestoreItem[];
  recreate_route: string | null;
  route_reason: string | null;
  /** Portainer's Git updates of the stack left on the old node (restore to another node). */
  updates?: GitUpdates | null;
  skip_safety_copy: boolean;
  checks: RestoreCheck[];
  checks_pending: boolean;
  checked_at: string | null;
  step: string | null;
  phase: string | null;
  origin_action: string | null;
  data_written: boolean;
  safety_copy_id: string | null;
  switched_at: string | null;
  downtime_ms: number | null;
  failure_reason: string | null;
  result: Record<string, unknown>;
  steps: RestoreStep[];
  children: RestoreChild[];
}

export interface RestoreSummary {
  id: string;
  state: string;
  run_state: string | null;
  mode: RestoreMode;
  stack_id: string;
  stack_name: string | null;
  copy_time: string | null;
  target_node_name: string | null;
  failure_reason: string | null;
  created_at: string;
}

export interface RestoreTarget {
  node_id: string;
  name: string;
  connected: boolean;
  active: boolean;
  eligible: boolean;
  reason: string | null;
  portainer: boolean;
  architecture: string | null;
  agent_version: string | null;
  is_stack_node: boolean;
}

export interface StackClaim {
  id: string;
  node_id: string;
  node_name: string | null;
  key: string;
  kind: "reserved" | "remnant";
  restore_id: string | null;
  /** Phase 2: the claim of a migration (shown on the migration page, not here). */
  migration_id?: string | null;
  origin_unreachable: boolean;
  detail: { containers?: { name: string; state: string; restart_policy?: string }[]; volumes?: string[]; seen_at?: string } | null;
  stopped_at: string | null;
  created_at: string;
}

export interface StartBody {
  name?: string;
  skip_safety_copy?: boolean;
  confirm_nonempty?: string[];
  confirm_overwrite_files?: boolean;
  accept_warnings?: string[];
}

const bg = (background?: boolean) => ({ background });

export const restoresApi = {
  list: (stackId?: string, opts: { background?: boolean } = {}) =>
    request<RestoreSummary[]>("GET", "/restores", { query: { stack_id: stackId }, ...bg(opts.background) }),
  get: (id: string, opts: { background?: boolean } = {}) =>
    request<RestoreDetail>("GET", `/restores/${encodeURIComponent(id)}`, bg(opts.background)),
  targets: (stackId: string, mode: RestoreMode) =>
    request<RestoreTarget[]>("GET", "/restores/targets", { query: { stack_id: stackId, mode } }),
  create: (body: { stack_id: string; copy_id: string; mode: RestoreMode; target_node_id?: string | null; route?: string }) =>
    request<{ restore_id: string }>("POST", "/restores", { body }),
  patch: (id: string, body: { items?: Partial<RestoreItem>[]; route?: string }) =>
    request<RestoreDetail>("PATCH", `/restores/${encodeURIComponent(id)}`, { body }),
  check: (id: string) => request<RestoreDetail>("POST", `/restores/${encodeURIComponent(id)}/check`),
  start: (id: string, body: StartBody, totp?: string) =>
    request<{ operation_id: string }>("POST", `/restores/${encodeURIComponent(id)}/start`, { body, totp }),
  cancel: (id: string) => request<{ state: string }>("POST", `/restores/${encodeURIComponent(id)}/cancel`),
  portainerRetry: (id: string) => request<{ state: string }>("POST", `/restores/${encodeURIComponent(id)}/portainer-retry`),
  route: (id: string) => request<{ state: string }>("POST", `/restores/${encodeURIComponent(id)}/route`, { body: { route: "agent" } }),
  startAnyway: (id: string, name: string, totp: string) =>
    request<{ operation_id: string }>("POST", `/restores/${encodeURIComponent(id)}/start-anyway`, { body: { name }, totp }),
  /** Closes an operation on a node whose outcome is unknown as failed; the restore goes on from there. */
  closeChild: (id: string, operationId: string, name: string, totp: string) =>
    request<{ state: string }>("POST", `/restores/${encodeURIComponent(id)}/children/${encodeURIComponent(operationId)}/close`, { body: { name }, totp }),
  retry: (id: string) => request<{ restore_id: string }>("POST", `/restores/${encodeURIComponent(id)}/retry`),
  undo: (id: string) => request<{ restore_id: string }>("POST", `/restores/${encodeURIComponent(id)}/undo`),
  claims: (stackId: string, opts: { background?: boolean } = {}) =>
    request<{ claims: StackClaim[]; history: { from_node_id: string | null; to_node_id: string; at: string; reason: string }[] }>(
      "GET",
      `/stacks/${encodeURIComponent(stackId)}/claims`,
      bg(opts.background),
    ),
  forgetClaim: (stackId: string, claimId: string, name: string) =>
    request<{ state: string }>("POST", `/stacks/${encodeURIComponent(stackId)}/claims/${encodeURIComponent(claimId)}/forget`, {
      body: { name },
    }),
};

/** Modes 1 and 3 ask for the typed stack name and a step-up code; mode 2 needs the admin role. */
export function needsStepUp(mode: RestoreMode): boolean {
  return mode !== "new_volumes";
}

export const FINAL_STATES = ["succeeded", "failed", "cancelled", "skipped"];

/** The page polls while the plan's checks or the run go on. */
export function isLive(r: RestoreDetail | null): boolean {
  if (!r) return true;
  if (r.state === "checking") return true;
  if (r.state !== "started") return false;
  return !FINAL_STATES.includes(r.run_state ?? "");
}

/** Portainer's Git updates of the old stack can still change after the run has ended. */
export const updatesOpen = (r: RestoreDetail | null): boolean => ["suspended", "restore_pending"].includes(r?.updates?.state ?? "");

/** A copy left on a node runs, or would at the next start of the node (the central's rule):
 * the names of its containers that do. Not when it was stopped after the inventory that saw them. */
export const runningAgain = (c: StackClaim): string[] =>
  c.stopped_at && c.detail?.seen_at && Date.parse(c.stopped_at) >= Date.parse(c.detail.seen_at)
    ? []
    : (c.detail?.containers ?? []).filter((x) => x.state === "running" || !["no", ""].includes(x.restart_policy ?? "")).map((x) => x.name);

/** The central still accepts a cancel (same rule as its `cancel`): not after the switch of
 * mode 3, not once the stack is being started, and not once Portainer has the create, unless
 * the run is waiting for Portainer. */
export function canCancel(r: RestoreDetail): boolean {
  if (!isLive(r) || r.state !== "started") return false;
  if (r.switched_at || ["start", "origin_start", "close"].includes(r.step ?? "")) return false;
  return !(r.result?.portainer_create_sent && r.phase !== "waiting_portainer");
}

/** "Recreate with Ferryway instead" while waiting for Portainer: refused once a create may
 * have reached Portainer (it could still deploy the stack). */
export function canSwitchRoute(r: RestoreDetail): boolean {
  return r.phase === "waiting_portainer" && !r.result?.portainer_create_sent;
}

/** Check results older than 30 minutes must be run again before the start. */
export function checksStale(r: RestoreDetail, now: number): boolean {
  if (!r.checked_at) return true;
  return now - Date.parse(r.checked_at) > 30 * 60 * 1000;
}

/** Why the node refused a check (the agent's typed failure, lower case; `unknown` when it sent
 * none). */
export const REFUSALS = [
  "unknown",
  "unspecified",
  "docker",
  "conflict",
  "volume_missing",
  "volume_not_local",
  "in_use",
  "used_outside_stack",
  "target_not_empty",
  "source_missing",
  "system_path",
  "unsupported_path",
  "repository",
  "restic",
  "helper",
  "definition_missing",
  "definition_invalid",
  "stack_exists",
  "network_missing",
  "image_unavailable",
  "files_differ",
  "compose",
  "start",
  "not_healthy",
  "cancelled",
  "timed_out",
  "stack_unknown",
  "own_container",
  "unsafe_setting",
  "target_outside_stack",
  "state",
] as const;

/** Message key of the code a failed check carries: the node's refusal, else the operation's
 * failure reason. */
export function refusalKey(code: unknown): string {
  if (typeof code === "string") {
    if ((REFUSALS as readonly string[]).includes(code)) return `restore.refusals.${code}`;
    if (isKnownReason(code)) return `activity.reasons.${code}`;
  }
  return "restore.refusals.unknown";
}

/** Message key of why the Portainer route failed: the restore's own texts, else the text of
 * the error Portainer's client reported; an HTTP status is named in the sentence. */
export function portainerErrorKey(code: string): string {
  if (/^http_\d{3}$/.test(code)) return "restore.portainerErrors.other";
  if (code === "deploy" || code === "deploy_unknown") return `restore.portainerErrors.${code}`;
  return codeKey(new ApiError(502, code), "portainer") ?? "restore.portainerErrors.other";
}

/** Parameters of a check message, lists joined for display. */
export function checkParams(c: RestoreCheck): Record<string, string | number> {
  const out: Record<string, string | number> = {};
  for (const [k, v] of Object.entries(c.params ?? {})) {
    if (Array.isArray(v)) out[k] = v.join(", ");
    else if (typeof v === "number") out[k] = v;
    else out[k] = v === null || v === undefined ? "" : String(v);
  }
  return out;
}

/** Non-empty targets a full restore overwrites: each must be ticked. */
export function nonEmptyTargets(r: RestoreDetail): string[] {
  const c = r.checks.find((x) => x.id === "targets");
  if (!c || c.level !== "yellow") return [];
  const t = c.params.targets;
  return Array.isArray(t) ? t.map(String) : [];
}

export interface StartReadiness {
  ok: boolean;
  red: RestoreCheck[];
  unaccepted: string[];
  missingTicks: string[];
  filesUnticked: boolean;
}

/** What still blocks the start: red checks (the safety copy one is lifted by its skip),
 * yellow warnings not accepted, non-empty targets not ticked, files not confirmed. */
export function readiness(
  r: RestoreDetail,
  choice: { accepted: string[]; ticked: string[]; overwriteFiles: boolean; skipSafety: boolean },
): StartReadiness {
  const red = r.checks.filter((c) => c.level === "red" && !(c.id === "safety_copy" && choice.skipSafety));
  const unaccepted = r.checks.filter((c) => c.level === "yellow" && !choice.accepted.includes(c.id)).map((c) => c.id);
  const missingTicks = r.mode === "full_stack" ? nonEmptyTargets(r).filter((t) => !choice.ticked.includes(t)) : [];
  const files = r.checks.find((c) => c.id === "recreate" && c.key.endsWith("files_differ"));
  const filesUnticked = Boolean(files) && !choice.overwriteFiles;
  return {
    ok: red.length === 0 && unaccepted.length === 0 && missingTicks.length === 0 && !filesUnticked && r.state === "ready",
    red,
    unaccepted,
    missingTicks,
    filesUnticked,
  };
}

/** The confirmation text: what will happen, in order (i18n keys with parameters). */
export function summaryLines(
  r: RestoreDetail,
  ctx: { stack: string; node: string; origin: string; date: string; originReachable: boolean; safetyCopy: boolean },
): { key: string; params: Record<string, string | number> }[] {
  const p = { stack: ctx.stack, node: ctx.node, origin: ctx.origin, date: ctx.date };
  if (r.mode === "in_place") {
    const lines = [];
    if (ctx.safetyCopy) lines.push({ key: "restore.summary.safetyCopy", params: p });
    lines.push({ key: "restore.summary.stopInPlace", params: p });
    lines.push({ key: "restore.summary.overwrite", params: p });
    lines.push({ key: "restore.summary.startAgain", params: p });
    return lines;
  }
  if (r.mode === "new_volumes") {
    const count = r.items.filter((i) => i.selected).length;
    return [{ key: "restore.summary.newVolumes", params: { ...p, count } }];
  }
  return [
    { key: "restore.summary.prepare", params: p },
    ctx.originReachable
      ? { key: "restore.summary.stopOrigin", params: { ...p, node: ctx.origin } }
      : { key: "restore.summary.originUnreachable", params: { ...p, node: ctx.origin } },
    { key: "restore.summary.writeArrival", params: p },
    { key: "restore.summary.recreate", params: p },
    { key: "restore.summary.switch", params: p },
  ];
}

/** Actions the progress page offers after a failure (design "Progress page"). */
export function failureActions(r: RestoreDetail): ("undo" | "retry" | "startAnyway")[] {
  if (r.run_state !== "failed" && r.run_state !== "cancelled") return [];
  const out: ("undo" | "retry" | "startAnyway")[] = [];
  const reason = r.run_state === "failed" ? (r.failure_reason ?? "") : "";
  if (r.run_state === "failed" && r.mode === "in_place" && r.safety_copy_id && r.data_written) out.push("undo");
  out.push("retry");
  // The stack may be left stopped (same rule as the central's start-anyway): never after the
  // switch of mode 3, where the stack already lives on the arrival node.
  const result = r.result ?? {};
  const leftDown =
    ["rollback_blocked", "hold_lost", "not_healthy", "recovery_hold"].includes(reason) ||
    result.healthy === false ||
    Boolean(result.origin_not_healthy) ||
    Boolean(result.stop_unknown);
  if (leftDown && !r.switched_at) out.push("startAnyway");
  return out;
}
