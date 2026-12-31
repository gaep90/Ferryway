// Phase 2: stack migrations (`/api/v1/migrations`). Self-contained: types, API calls and the
// pure helpers of the migration pages (docs/dev/phase2-design.md, "REST API"). The central
// computes every `can` flag: the pages show an action only when its flag is true and never
// re-implement the rules.
import { request } from "@/api/client";

export const MIGRATION_STATES = [
  "checking",
  "ready",
  "precopying",
  "precopied",
  "switch_checking",
  "switching",
  "rolling_back",
  "rolled_back",
  "rollback_failed",
  "pending_confirmation",
  "returning",
  "cleaning",
  "closed",
  "returned",
  "cancelled",
  "failed",
] as const;
export type MigrationState = (typeof MIGRATION_STATES)[number];

/** States after which the migration is a record only (the central's final states). */
export const FINAL_MIGRATION_STATES: readonly string[] = ["closed", "returned", "cancelled", "failed"];
/** States in which a stretch or the checks run on the nodes. */
const RUNNING_STATES: readonly string[] = ["checking", "precopying", "switch_checking", "switching", "rolling_back", "returning", "cleaning"];

export type CheckLevel = "red" | "yellow" | "green";

/** Portainer's Git updates (webhook, polling) of a stack that Ferryway keeps stopped on a node
 * (`updates` of a migration and of a restore). Without `kinds`, only Portainer's record of a
 * moved stack is still to be put right. */
export interface GitUpdates {
  state: "suspended" | "restore_pending" | "restored" | "dropped";
  kinds: string[];
}

/** One check row: one per (check, outcome), every subject in `params.items` (P32). */
export interface MigrationCheckRow {
  check: string;
  outcome: string;
  level: CheckLevel;
  params: Record<string, unknown>;
  /** The params changed since the last run: a yellow row must be accepted again. */
  changed: boolean;
}

/** Every (check, outcome) of the contract's check table, each with its text
 * `migration.checks.<check>.<outcome>`. */
export const CHECK_OUTCOMES: Readonly<Record<string, readonly string[]>> = {
  role: ["not_admin"],
  recovery_hold: ["held"],
  nodes: ["unreachable", "revoked", "same_node", "portainer_down"],
  agent: ["too_old"],
  stack_busy: ["migration_open", "restore_open", "backup_unknown", "destination_change", "backup_waiting"],
  stack_running: ["not_running"],
  repository: ["missing", "password_mismatch", "unreachable", "none", "check_failed"],
  copy_source: ["recent", "hot", "database_old", "database_none", "items_not_in_copy"],
  items: ["nothing", "excluded_copied", "changed"],
  ports: ["taken", "address_missing", "stopped_container", "not_available", "undeclared", "free"],
  networks: ["conflict", "subnet_overlap", "new_subnet", "other_subnet", "labels_differ", "create", "same"],
  macvlan: [
    "parent_missing",
    "no_candidate",
    "parent_busy",
    "parent_shared_idle",
    "not_probeable",
    "same",
    "chosen",
    "vlan_created",
    "addresses_kept",
  ],
  images: ["unavailable", "digest_unavailable", "changed_locally", "tag_in_use", "copy", "tag_moved", "tag_exists", "pullable", "present"],
  architecture: ["different"],
  disk: ["short", "unknown", "enough"],
  names: ["taken", "earlier_attempt", "own", "reusable"],
  binds: ["not_empty", "file_bind", "unsupported", "earlier_attempt", "system_missing", "create", "own"],
  recreate: [
    "unsafe_setting",
    "stack_exists",
    "portainer_changed",
    "leaves_portainer",
    "portainer_new_stack",
    "agent_route",
    "definition_docker",
    "pull_policy",
    "definition_drift",
    "portainer_move",
    "updates_suspended",
    "agent",
  ],
};

export interface MigrationStep {
  name: string;
  state: string;
  started_at: string | null;
  finished_at: string | null;
  message: string | null;
}

export interface MigrationChild {
  id: string;
  type: string;
  state: string;
  node_id: string | null;
  step: string | null;
  progress: { percent: number; bytes_done: number; total_bytes: number } | null;
  failure_reason: string | null;
}

export interface MigrationCan {
  cancel: boolean;
  precopy: boolean;
  switch: boolean;
  confirm: boolean;
  return: boolean;
  start_origin: boolean;
  /** The new node is lost: back to the old one without it (from the confirmation, and from a
   * rollback that failed). */
  return_lost?: boolean;
  start_origin_lost?: boolean;
  /** A return left the stack down on the new node: start it there again. */
  start_new?: boolean;
  arrival_stop: boolean;
  remove_prepared: boolean;
  close: boolean;
  retry: boolean;
  retry_cleanup: boolean;
  portainer_retry: boolean;
  check: boolean;
  edit_choices: boolean;
}

export interface MigrationSummary {
  id: string;
  stack_id: string;
  stack_name: string;
  from_node_id: string;
  from_node_name: string | null;
  to_node_id: string;
  to_node_name: string | null;
  state: MigrationState;
  created_at: string;
  updated_at: string;
  switched_at: string | null;
  waiting_days: number | null;
  failure_reason: string | null;
}

export interface MigrationChoices {
  accepted: string[];
  macvlan_parents: Record<string, string>;
  images_from?: ImagesFrom;
}

export interface MigrationDetail extends MigrationSummary {
  checks: MigrationCheckRow[];
  checks_pending: boolean;
  checked_at: string | null;
  choices: MigrationChoices;
  precopy: {
    copy_id: string | null;
    copy_time: string | null;
    hot: boolean;
    finished_at: string | null;
    duration_ms: number | null;
    /** How long its step "data" took (contract, "Fields the web also reads"). */
    data_ms?: number | null;
  } | null;
  /** Why the copy with the stack stopped reads every file (`FULL_CHECK_LINES`); null: it reads
   * only what changed. */
  final_full_check: string | null;
  operation_id: string | null;
  steps: MigrationStep[];
  children: MigrationChild[];
  stopped_at: string | null;
  downtime_ms: number | null;
  max_downtime_minutes: number | null;
  failure_step: string | null;
  /** Whether the last start on the old node (undo, return, "start on the old node") left the stack
   * healthy; null or absent when there was none, or when the central does not say. */
  origin_healthy?: boolean | null;
  /** Only in `rollback_failed`: one of `BLOCKED_BY`, or null (also once "stop it again" worked). */
  blocked_by?: string | null;
  /** The same for the new node (switch, way back of a return, "start it again" there). */
  arrival_healthy?: boolean | null;
  /** The old node's data after a return: written in part, or brought back. */
  origin_data?: "partial" | "returned" | null;
  /** The copy a return made on the new node. */
  return_copy?: { copy_id: string; copy_time: string } | null;
  /** `portainer_move`: Portainer moves its own stack to another of its environments. */
  route: "portainer" | "portainer_move" | "agent_compose" | "agent_description" | null;
  route_reason: string | null;
  /** Portainer's Git updates of the stack, paused from the switch to the end. */
  updates?: GitUpdates | null;
  addresses: {
    old_address: string | null;
    new_address: string | null;
    ports: { port: number; protocol: string }[];
    macvlan: { network: string; ip: string }[];
  } | null;
  left: {
    node_id: string;
    node_name: string | null;
    containers: string[];
    volumes: { name: string; size: number | null }[];
    binds: string[];
    kept: { kind: string; name: string; reason: string | null }[];
  } | null;
  prepared: {
    containers: string[];
    volumes: string[];
    networks: string[];
    images: string[];
    binds: string[];
    portainer_stack: boolean;
  } | null;
  can: MigrationCan;
  confirmed_by: string | null;
  confirmed_at: string | null;
  retry_of: string | null;
  expires_at: string | null;
}

export interface MigrationTarget {
  node_id: string;
  name: string;
  connected: boolean;
  portainer: { instance_id: string; environment_name: string | null } | null;
  architecture: string | null;
  agent_version: string | null;
  eligible: boolean;
  reason: string | null;
  /** Who creates the stack there (one of `TARGET_ROUTES`). */
  route?: string;
}

export interface MigrationTargets {
  migratable: { ok: boolean; reason: string | null };
  targets: MigrationTarget[];
}

/** Reasons a node cannot receive a stack, and why a stack cannot be migrated. */
export const TARGET_REASONS = ["not_connected", "portainer_down", "revoked", "agent_too_old", "architecture"] as const;
export const NOT_MIGRATABLE_REASONS = ["portainer_down", "no_definition", "missing", "migration_open"] as const;
/** Where the new node gets the stack's images: from the old node, or downloaded again. */
export const IMAGES_FROM = ["old_node", "registry"] as const;
export type ImagesFrom = (typeof IMAGES_FROM)[number];

/** Who creates the stack on a node (`targets[].route`), texts `migration.target.routes.<route>`. */
export const TARGET_ROUTES = ["portainer_move", "portainer", "agent"] as const;
/** What a Portainer stack has and one created again does not (`params.items` of the rows
 * `recreate.portainer_new_stack`, `leaves_portainer`, `updates_suspended`), texts
 * `migration.portainerLost.items.<name>`. */
export const PORTAINER_LOST = ["git", "webhook", "updates", "access"] as const;

/** Failure reasons (`failure_reason`), each with its text `migration.failures.<code>`. */
export const FAILURE_REASONS = [
  "central_restarted",
  "recovery_hold",
  "checks_failed",
  "checks_stale",
  "definition_changed",
  "origin_stop_failed",
  "origin_stop_unknown",
  "final_copy_failed",
  "final_copy_incomplete",
  "final_copy_meta",
  "downtime_limit",
  "cancelled",
  "data_failed",
  "address_in_use",
  "address_probe_failed",
  "recreate_failed",
  "portainer_no_image",
  "portainer_unavailable",
  "portainer_ambiguous",
  "not_healthy",
  "rollback_blocked",
  "portainer_deploy_unknown",
  "portainer_stack_changed",
  "updates_not_suspended",
  "origin_not_healthy",
  "precopy_failed",
  "arrival_changed",
  "image_failed",
  "node_revoked",
  "stack_deleted",
  "remnant_running",
  "queue_expired",
  "expired",
  // Reasons of the fast checks at the start of a stretch and of the clean-up's own step.
  "arrival_unreachable",
  "origin_unreachable",
  "origin_gone",
  "failed",
  "closed_without_cleanup",
  // The central's codes read together with the step that failed (`failureKey`).
  "return_copy_failed",
  "return_stop_failed",
  "return_stop_unknown",
  "return_data_failed",
  "origin_start_failed",
  "arrival_not_healthy",
  "items_changed",
  "old_stack_running",
  "arrival_back",
  "origin_key_taken",
  "remove_failed",
] as const;

/** What keeps the old stack stopped after an undo that could not end (`blocked_by`), each with its
 * text `migration.blockedBy.<code>`. */
export const BLOCKED_BY = ["arrival_running", "arrival_stop_failed", "portainer_deploying", "portainer_stack_left", "origin_stop_unknown", "origin_stop_failed"] as const;

/** Why one operation on a node failed (`children[].failure_reason`): the agent's failure enums
 * of phase 2 and of the restore operations a migration reuses, lower case, and the codes the
 * central gives an operation it could not send or finish. Each has its text
 * `migration.childFailures.<code>`; a backup inside a migration uses `activity.reasons`. */
export const CHILD_FAILURES = [
  // MigrationFailure
  "docker",
  "helper",
  "stack_unknown",
  "stack_held",
  "hold_missing",
  "running",
  "started_during_copy",
  "copy",
  "repository",
  "restic",
  "image_missing",
  "not_in_stack",
  "image_changed_locally",
  "by_digest",
  "stream",
  "unexpected_tag",
  "tag_exists",
  "tag_in_use",
  "image_corrupt",
  "load",
  "network_missing",
  "not_probeable",
  "cancelled",
  "timed_out",
  "journal",
  "host_view",
  // RestoreFailure
  "conflict",
  "volume_missing",
  "volume_not_local",
  "in_use",
  "used_outside_stack",
  "target_not_empty",
  "source_missing",
  "system_path",
  "unsupported_path",
  "definition_missing",
  "definition_invalid",
  "stack_exists",
  "image_unavailable",
  "files_differ",
  "compose",
  "start",
  "not_healthy",
  "own_container",
  "unsafe_setting",
  "target_outside_stack",
  "state",
  // StackFailure
  "stop",
  "policy",
  "hold_not_found",
  "held",
  // The central: never sent, refused by the node, or closed by hand.
  "portainer_other_instance",
  "agent_outdated",
  "central_restarted",
  "closed_by_admin",
  "expired",
  "failed",
  "invalid",
  "node_busy",
  "node_not_connected",
  "node_revoked",
  "parent_not_running",
  "plan_invalid",
  "rejected",
  "repository_not_ready",
  "unknown",
] as const;

/** Why an object stayed on a node after a removal: the agent's `RemovedObject.reason`, and
 * `bind` for the folders the central never asks to remove. */
export const KEPT_REASONS = ["in_use_outside", "outside_stack", "attached", "not_labelled", "not_held", "remove_failed", "bind", "external_network", "image", "compose_folder", "in_use", "other_instance", "not_removed"] as const;
export const OBJECT_KINDS = ["container", "volume", "network", "image", "bind", "compose_folder", "portainer_stack"] as const;

/** The four stretches (parent operations), named in Activity as `activity.types.<type>`. */
export const MIGRATION_PARENT_TYPES = ["migration.precopy", "migration.switch", "migration.return", "migration.cleanup"] as const;

/** Operation types a migration sends to the nodes (P16), named `migration.childTypes.<type>`. */
export const MIGRATION_CHILD_TYPES = [
  "migration.source.check",
  "migration.check",
  "migration.copy",
  "image.export",
  "image.import",
  "network.address_probe",
  "stack.remove",
] as const;

/** Steps of the four stretches (P14 and "State machine"), texts `migration.stepNames.<name>`. */
export const STRETCH_STEPS = [
  "recheck",
  "prepare",
  "source",
  "definition",
  "updates",
  "stop",
  "final_copy",
  "data",
  "address_probe",
  "images",
  "recreate",
  "health",
  "switch",
  "copy",
  "stop_new",
  "switch_back",
  "start_old",
  "portainer",
  "remove",
  "close",
  "rollback",
] as const;

/** Error codes of the migration routes (contract, "Error codes"). */
export const MIGRATION_ERROR_CODES = [
  "migration_open",
  "migration_in_progress",
  "stack_not_migratable",
  "target_not_eligible",
  "checks_failed",
  "checks_stale",
  "warnings_not_accepted",
  "macvlan_choice_missing",
  "node_busy",
  "round_running",
  "destination_change_running",
  "recovery_hold",
  "arrival_running",
  "arrival_unreachable",
  "arrival_not_running",
  "origin_unreachable",
  "origin_gone",
  "remnant_running",
  "wrong_state",
  "name_mismatch",
  "outcome_unknown",
  "origin_data_partial",
  "arrival_not_lost",
  "origin_key_taken",
  "old_stack_running",
  "items_changed",
] as const;

const bg = (background?: boolean) => ({ background });
const path = (id: string, action = "") => `/migrations/${encodeURIComponent(id)}${action ? `/${action}` : ""}`;

export const migrationsApi = {
  list: (filters: { stack_id?: string; open?: boolean; cursor?: string; limit?: number } = {}, opts: { background?: boolean } = {}) =>
    request<{ items: MigrationSummary[]; next_cursor: string | null }>("GET", "/migrations", {
      query: {
        stack_id: filters.stack_id,
        open: filters.open === undefined ? undefined : String(filters.open),
        cursor: filters.cursor,
        limit: filters.limit === undefined ? undefined : String(filters.limit),
      },
      ...bg(opts.background),
    }),
  targets: (stackId: string) => request<MigrationTargets>("GET", "/migrations/targets", { query: { stack_id: stackId } }),
  create: (stackId: string, targetNodeId: string, imagesFrom: ImagesFrom = "old_node") =>
    request<{ migration_id: string }>("POST", "/migrations", { body: { stack_id: stackId, target_node_id: targetNodeId, images_from: imagesFrom } }),
  get: (id: string, opts: { background?: boolean } = {}) => request<MigrationDetail>("GET", path(id), bg(opts.background)),
  patch: (id: string, choices: Partial<MigrationChoices>) => request<MigrationDetail>("PATCH", path(id), { body: { choices } }),
  check: (id: string) => request<unknown>("POST", path(id, "check")),
  precopy: (id: string) => request<{ operation_id: string }>("POST", path(id, "precopy")),
  switch: (id: string, name: string, totp: string) =>
    request<{ operation_id: string }>("POST", path(id, "switch"), { body: { name }, totp }),
  cancel: (id: string) => request<MigrationDetail>("POST", path(id, "cancel")),
  portainerRetry: (id: string) => request<unknown>("POST", path(id, "portainer-retry")),
  return: (id: string, name: string, copyFirst: boolean, totp: string) =>
    request<{ operation_id: string }>("POST", path(id, "return"), { body: { name, copy_first: copyFirst }, totp }),
  /** Back to the old node without the new one, which is lost: nothing is copied from it. */
  returnLost: (id: string, name: string, totp: string) =>
    request<{ operation_id: string }>("POST", path(id, "return"), { body: { name, copy_first: false, arrival_lost: true }, totp }),
  startNew: (id: string, name: string, totp: string) => request<{ operation_id: string }>("POST", path(id, "start-new"), { body: { name }, totp }),
  confirm: (id: string, name: string, totp: string) => request<unknown>("POST", path(id, "confirm"), { body: { name }, totp }),
  close: (id: string, name: string, totp: string) => request<MigrationDetail>("POST", path(id, "close"), { body: { name }, totp }),
  retryCleanup: (id: string) => request<unknown>("POST", path(id, "retry-cleanup")),
  startOrigin: (id: string, name: string, totp: string) => request<unknown>("POST", path(id, "start-origin"), { body: { name }, totp }),
  startOriginLost: (id: string, name: string, totp: string) =>
    request<unknown>("POST", path(id, "start-origin"), { body: { name, arrival_lost: true }, totp }),
  arrivalStop: (id: string) => request<{ operation_id: string }>("POST", path(id, "arrival-stop")),
  removePrepared: (id: string, name: string, totp?: string) =>
    request<unknown>("POST", path(id, "remove-prepared"), { body: { name }, totp }),
  retry: (id: string) => request<{ migration_id: string }>("POST", path(id, "retry")),
  closeChild: (id: string, operationId: string, name: string, totp: string) =>
    request<MigrationDetail>("POST", path(id, `children/${encodeURIComponent(operationId)}/close`), { body: { name }, totp }),
};

export const isFinal = (state: string): boolean => FINAL_MIGRATION_STATES.includes(state);
export const isOpen = (state: string): boolean => !isFinal(state);

/** Row id `<check>.<outcome>`, the value listed in `choices.accepted`. */
export const rowId = (row: Pick<MigrationCheckRow, "check" | "outcome">): string => `${row.check}.${row.outcome}`;

/** Text key of a row. */
export const rowKey = (row: Pick<MigrationCheckRow, "check" | "outcome">): string => `migration.checks.${row.check}.${row.outcome}`;

const LEVEL_ORDER: Record<CheckLevel, number> = { red: 0, yellow: 1, green: 2 };

/** Red rows first, then yellow, then green; the central's order is kept inside a level. */
export function sortRows(rows: MigrationCheckRow[]): MigrationCheckRow[] {
  return rows
    .map((row, i) => ({ row, i }))
    .sort((a, b) => LEVEL_ORDER[a.row.level] - LEVEL_ORDER[b.row.level] || a.i - b.i)
    .map((x) => x.row);
}

/** True while something runs on the central or the nodes: the page polls every 2 s then. */
export function isLive(m: MigrationDetail | null): boolean {
  if (!m) return true;
  // A clean-up that stopped stays in `cleaning` and waits for "Try the clean-up again".
  const stopped = m.state === "cleaning" && m.can.retry_cleanup;
  if ((RUNNING_STATES.includes(m.state) && !stopped) || m.checks_pending) return true;
  if (m.steps.some((s) => s.state === "running")) return true;
  return m.children.some((c) => ["waiting", "sent", "running"].includes(childState(c.state)));
}

/** State of an operation as Activity names it: the detail carries the stored state, where a
 * queued operation is `pending`. */
export const childState = (state: string): string => (state === "pending" ? "waiting" : state);

/** Text key of a migration's failure. Two codes mean something else on the way back: there the
 * copy is made and the stack stopped on the new node. */
export function failureKey(code: string, step?: string | null): string {
  if (step === "copy" && code === "final_copy_failed") return "migration.failures.return_copy_failed";
  if (step === "stop_new" && code === "origin_stop_failed") return "migration.failures.return_stop_failed";
  return `migration.failures.${code}`;
}

/** Text keys of an operation's failure, in the order they are tried. */
export const childFailureKeys = (code: string): string[] => [`migration.childFailures.${code}`, `migration.failures.${code}`, `activity.reasons.${code}`];

/** The steps as they went. The central leaves the step that failed open while it rolls back, then
 * closes every open step as failed, the rollback included: here the failed step is failed at
 * once, and a rollback that brought the stack back is done. A rollback that never started is not
 * listed: it is no step of a switch that works. */
export function shownSteps(m: Pick<MigrationDetail, "steps" | "state" | "failure_step"> & Partial<Pick<MigrationDetail, "children" | "from_node_id" | "origin_healthy">>): MigrationStep[] {
  const undoing = m.state === "rolling_back" || returnUndoing(m);
  const back = m.state === "rolled_back" && !originStartFailed({ children: m.children ?? [], from_node_id: m.from_node_id ?? "", origin_healthy: m.origin_healthy });
  return m.steps
    .filter((s) => s.name !== "rollback" || !["pending", "skipped"].includes(s.state))
    .map((s) => {
      if (undoing && s.name === m.failure_step && s.state === "running") return { ...s, state: "failed" };
      if (back && s.name === "rollback" && s.state === "failed") return { ...s, state: "done", message: null };
      return s;
    });
}

/** A return that could not go on: the stack starts again on the new node. */
export function returnUndoing(m: Pick<MigrationDetail, "steps" | "state">): boolean {
  return m.state === "returning" && m.steps.some((s) => s.name === "rollback" && s.state === "running");
}

/** A return without the new node, which was lost: nothing was stopped there. */
export function returnedWithoutNew(m: Pick<MigrationDetail, "steps">): boolean {
  return m.steps.some((s) => s.name === "stop_new" && s.state === "skipped");
}

/** Text keys of a step, in the order they are tried: the return has two steps with the name of
 * a step of the switch that work the other way, and a stack that Portainer moved is not removed
 * from it. */
export function stepNameKeys(name: string, steps: Pick<MigrationStep, "name">[], route: MigrationDetail["route"] = null): string[] {
  const back = steps.some((s) => s.name === "stop_new");
  return [...(back ? [`migration.returnStepNames.${name}`] : []), ...(route === "portainer_move" ? [`migration.moveStepNames.${name}`] : []), `migration.stepNames.${name}`];
}

/** The last start of the stack on the old node did not end well, although the migration is
 * `rolled_back`: the central reaches that state whether or not the stack became healthy. */
export function originStartFailed(m: Pick<MigrationDetail, "children" | "from_node_id" | "origin_healthy">): boolean {
  if (typeof m.origin_healthy === "boolean") return !m.origin_healthy;
  const starts = m.children.filter((c) => c.type === "stack.start" && c.node_id === m.from_node_id);
  return starts.at(-1)?.state === "failed";
}

/** Whether the last "stop it again on the new node" ended (`rollback_failed`). */
export function arrivalStopState(m: Pick<MigrationDetail, "children" | "to_node_id">): string | null {
  const stops = m.children.filter((c) => c.type === "stack.stop" && c.node_id === m.to_node_id);
  const last = stops.at(-1);
  return last ? childState(last.state) : null;
}

/** An undo that could not end, whose stop on the new node was then repeated and worked: nothing
 * keeps the old stack stopped any more. */
export const stoppedOnBoth = (m: Pick<MigrationDetail, "state" | "failure_reason" | "blocked_by">): boolean =>
  m.state === "rollback_failed" && m.failure_reason === "rollback_blocked" && m.blocked_by === null;

/** Where the stack is and whether it runs, for the line that opens the page. `null`: the page
 * cannot tell (the stack or a node is gone). */
export type Situation = "onOld" | "offOld" | "onNew" | "down" | "unsure" | "unsureOld" | "partNew" | "partOld" | null;
export function situationOf(m: MigrationDetail): Situation {
  const step = (name: string) => m.steps.find((s) => s.name === name)?.state ?? "pending";
  const old = m.checks.some((r) => r.check === "stack_running" && r.outcome === "not_running") ? "offOld" : "onOld";
  switch (m.state) {
    case "rollback_failed":
      // The stop on the old node is what has no outcome: nothing was created on the new one yet.
      if (m.failure_reason === "origin_stop_unknown") return "unsureOld";
      if (m.blocked_by === "origin_stop_failed") return "partOld";
      if (m.blocked_by === "arrival_running") return "partNew";
      return stoppedOnBoth(m) ? "down" : "unsure";
    case "rolling_back":
      return m.stopped_at ? "down" : old;
    case "switching":
      // `stopped_at` may still be the one of an earlier switch that was undone.
      return m.stopped_at && !m.steps.some((s) => s.name === "stop" && ["pending", "running"].includes(s.state)) ? "down" : old;
    case "rolled_back":
      return originStartFailed(m) ? null : "onOld";
    // The title of the page already says that the stack runs on the new node.
    case "pending_confirmation":
    case "closed":
      return null;
    case "cleaning":
      return "onNew";
    case "precopying":
      // Without a backup of a database, the pre-copy makes one: it stops the stack for a while.
      return step("source") === "running" && m.checks.some((r) => r.check === "copy_source" && r.outcome === "database_none") ? null : old;
    case "returning":
      if (step("start_old") === "done") return "onOld";
      if (step("rollback") === "done") return "onNew";
      // Without the new node Ferryway cannot tell what runs there.
      if (step("stop_new") === "skipped") return null;
      return step("stop_new") === "done" || step("rollback") === "running" ? "down" : "onNew";
    case "returned":
      return m.failure_reason ? null : "onOld";
    default:
      return ["node_revoked", "stack_deleted"].includes(m.failure_reason ?? "") ? null : old;
  }
}

/** Check results older than 30 minutes must be run again (contract, "Checks"). */
export function checksStale(m: Pick<MigrationDetail, "checked_at">, now: number): boolean {
  if (!m.checked_at) return true;
  return now - Date.parse(m.checked_at) > 30 * 60 * 1000;
}

/** Wizard step of a state (1 arrival node, 2 checks, 3 pre-copy, 4 switch, 5 confirmation),
 * and whether the migration stopped there (cancelled or failed). */
export function phaseOf(m: Pick<MigrationDetail, "state" | "failure_step" | "switched_at" | "precopy">): { step: number; stopped: boolean } {
  switch (m.state) {
    case "checking":
    case "ready":
      return { step: 2, stopped: false };
    case "precopying":
      return { step: 3, stopped: false };
    case "precopied":
    case "switch_checking":
    case "switching":
    case "rolling_back":
    case "rolled_back":
    case "rollback_failed":
      return { step: 4, stopped: false };
    case "pending_confirmation":
    case "returning":
    case "cleaning":
    case "returned":
    case "closed":
      return { step: 5, stopped: false };
    default: {
      const s = m.failure_step ?? "";
      if (m.switched_at) return { step: 5, stopped: true };
      if (["definition", "updates", "stop", "final_copy", "address_probe", "recreate", "health", "switch", "rollback"].includes(s)) {
        return { step: 4, stopped: true };
      }
      if (m.precopy || ["prepare", "source", "data", "images"].includes(s)) return { step: 3, stopped: true };
      return { step: 2, stopped: true };
    }
  }
}

export interface Readiness {
  ok: boolean;
  red: MigrationCheckRow[];
  unaccepted: string[];
  macvlanMissing: string[];
  stale: boolean;
  pending: boolean;
}

/** Networks of `macvlan.parent_missing` rows with no interface chosen yet. */
export function macvlanMissing(m: Pick<MigrationDetail, "checks" | "choices">): string[] {
  const out: string[] = [];
  for (const row of m.checks) {
    if (row.check !== "macvlan" || row.outcome !== "parent_missing") continue;
    for (const item of macvlanItems(row)) if (!m.choices.macvlan_parents[item.network]) out.push(item.network);
  }
  return out;
}

/** What still blocks the pre-copy or the switch: red rows, yellow rows not accepted (a changed
 * row must be accepted again: the central drops its id), macvlan choices, stale or pending
 * checks. The central checks all of it again. */
export function readiness(m: MigrationDetail, now: number): Readiness {
  const red = m.checks.filter((r) => r.level === "red");
  const unaccepted = m.checks.filter((r) => r.level === "yellow" && !m.choices.accepted.includes(rowId(r))).map(rowId);
  const missing = macvlanMissing(m);
  const stale = checksStale(m, now);
  const pending = m.checks_pending || m.state === "checking" || m.state === "switch_checking";
  return { ok: !red.length && !unaccepted.length && !missing.length && !stale && !pending, red, unaccepted, macvlanMissing: missing, stale, pending };
}

export interface MacvlanItem {
  network: string;
  parent: string;
  candidates: string[];
}

/** The networks of a macvlan row (`params.items`: `{network, parent, candidates}`). */
export function macvlanItems(row: MigrationCheckRow): MacvlanItem[] {
  const items = Array.isArray(row.params.items) ? row.params.items : [];
  return items.flatMap((x) => {
    if (!x || typeof x !== "object") return [];
    const o = x as Record<string, unknown>;
    if (typeof o.network !== "string") return [];
    return [
      {
        network: o.network,
        parent: typeof o.parent === "string" ? o.parent : "",
        candidates: Array.isArray(o.candidates) ? o.candidates.map(String) : [],
      },
    ];
  });
}

export interface ImageItem {
  reference: string;
  size: number | null;
  services: string[];
}

/** The images of an `images.copy` row (`params.items`: `{reference, size, services}`). */
export function imageItems(row: MigrationCheckRow): ImageItem[] {
  const items = Array.isArray(row.params.items) ? row.params.items : [];
  return items.flatMap((x) => {
    if (typeof x === "string") return [{ reference: x, size: null, services: [] }];
    if (!x || typeof x !== "object") return [];
    const o = x as Record<string, unknown>;
    const reference = typeof o.reference === "string" ? o.reference : typeof o.name === "string" ? o.name : "";
    if (!reference) return [];
    return [{ reference, size: typeof o.size === "number" ? o.size : null, services: Array.isArray(o.services) ? o.services.map(String) : [] }];
  });
}

/** Translates a key; the pages pass `t`. */
export type Translate = (key: string, params?: Record<string, string | number>) => string;

const str = (v: unknown): string => (typeof v === "string" ? v : "");
/** A stack key ("compose:notes", "container:tool") as its name. */
export const keyName = (key: string): string => key.replace(/^(compose|container|portainer):/, "");

/** One subject of a row in the words of the page: who holds a port, which settings of a network
 * differ, what kind of object has the same name. Falls back to `itemText`. */
export function itemLabel(
  row: Pick<MigrationCheckRow, "check" | "outcome">,
  item: unknown,
  ctx: { from: string; to: string },
  t: Translate,
  bytes: (n: number) => string = String,
): string {
  const text = itemText(item);
  if (row.check === "nodes" && (item === "origin" || item === "arrival")) return item === "origin" ? ctx.from : ctx.to;
  if (row.check === "names" && typeof item === "string") {
    return t(item.startsWith("portainer:") ? "migration.items.portainerStack" : "migration.items.stack", { name: keyName(item) });
  }
  if (row.check === "recreate" && (PORTAINER_LOST as readonly string[]).includes(text)) return t(`migration.portainerLost.items.${text}`);
  if (!item || typeof item !== "object") return text;
  const o = item as Record<string, unknown>;
  if (row.check === "ports" && o.port !== undefined) {
    const name = o.host_ip ? `${str(o.host_ip)}:${text}` : text;
    if (str(o.container)) return t("migration.items.portContainer", { name, container: str(o.container) });
    return o.holder === "listener" ? t("migration.items.portListener", { name }) : name;
  }
  // What the last copy lacks, with its size when the central knows it.
  if (row.check === "copy_source" && typeof o.size === "number") return `${text} (${bytes(o.size)})`;
  if (row.check === "networks") {
    const settings = Array.isArray(o.settings) ? o.settings.map(String).join(", ") : "";
    if (settings) return t("migration.items.settings", { name: text, settings });
    if (str(o.with)) return t("migration.items.overlaps", { name: text, other: str(o.with) });
  }
  if (row.check === "macvlan" && str(o.parent)) {
    if (["chosen", "same", "parent_busy", "parent_shared_idle", "vlan_created"].includes(row.outcome)) {
      return t("migration.items.parent", { name: text, parent: str(o.parent) });
    }
  }
  if (row.check === "names") {
    const kind = (OBJECT_KINDS as readonly string[]).includes(str(o.kind)) ? t(`migration.kinds.${str(o.kind)}`) : t("migration.kinds.other");
    const status = ["volume_not_empty", "volume_differs"].includes(str(o.status)) ? str(o.status) : "";
    return t(status ? `migration.items.${status}` : "migration.items.kind", { name: keyName(text), kind });
  }
  return text;
}

/** One subject of a row as text: a string as it is, a port as "8080/tcp", an object by its
 * name, reference, path or network. */
export function itemText(item: unknown): string {
  if (item === null || item === undefined) return "";
  if (typeof item !== "object") return String(item);
  const o = item as Record<string, unknown>;
  if (o.port !== undefined) return `${String(o.port)}/${typeof o.protocol === "string" ? o.protocol : "tcp"}`;
  for (const k of ["name", "reference", "path", "network", "ip"]) if (typeof o[k] === "string") return o[k] as string;
  return "";
}

/** Parameters the row texts may use: sizes formatted, dates formatted, lists joined. */
const BYTE_PARAMS = ["free", "need", "margin", "size"];

export function rowParams(
  row: MigrationCheckRow,
  ctx: { from: string; to: string; stack: string },
  fmt: { bytes: (n: number) => string; date: (s: string) => string; t?: Translate },
): Record<string, string | number> {
  const out: Record<string, string | number> = { ...ctx, items: "", date: "", reason: "", free: "", need: "", margin: "" };
  for (const [k, v] of Object.entries(row.params ?? {})) {
    if (Array.isArray(v)) {
      const texts = v.map((x) => (fmt.t ? itemLabel(row, x, ctx, fmt.t, fmt.bytes) : itemText(x))).filter(Boolean);
      // The central lists at most 200 subjects and counts the rest.
      if (k === "items" && fmt.t && typeof row.params.more === "number") texts.push(fmt.t("migration.items.more", { n: row.params.more }));
      out[k] = texts.join(", ");
    }
    else if (typeof v === "number") out[k] = BYTE_PARAMS.includes(k) ? fmt.bytes(v) : v;
    else if (k === "date" && typeof v === "string") out[k] = fmt.date(v);
    else out[k] = v === null || v === undefined ? "" : String(v);
  }
  return out;
}

type Line = { key: string; params: Record<string, string | number> };

/** How long the pre-copy took to read and write the data, or null: the switch does the same step
 * again with the stack stopped. The steps are the pre-copy's only until a switch starts. */
export function precopyDataMs(m: Pick<MigrationDetail, "precopy" | "steps">): number | null {
  if (typeof m.precopy?.data_ms === "number") return m.precopy.data_ms;
  if (!m.steps.some((s) => s.name === "prepare")) return null;
  const data = m.steps.find((s) => s.name === "data" && s.state === "done");
  return data?.started_at && data.finished_at ? Date.parse(data.finished_at) - Date.parse(data.started_at) : null;
}

/** The networks where containers keep fixed addresses the switch checks before it creates the
 * stack (row `macvlan.addresses_kept`), with the addresses when the row carries them. */
export function probedAddresses(m: Pick<MigrationDetail, "checks">): { networks: string[]; ips: string[] } {
  const items = m.checks.filter((r) => r.check === "macvlan" && r.outcome === "addresses_kept").flatMap((r) => (Array.isArray(r.params.items) ? r.params.items : []));
  const ips = items.flatMap((x) => (x && typeof x === "object" && Array.isArray((x as { ips?: unknown }).ips) ? (x as { ips: unknown[] }).ips.map(String) : []));
  return { networks: items.map(itemText).filter(Boolean), ips };
}

type SummaryContext = { stack: string; from: string; to: string; date: (s: string) => string; duration?: (ms: number) => string };

/** Text of the switch summary for each reason to read every file with the stack stopped. */
export const FULL_CHECK_LINES: Record<string, string> = {
  first_copy: "migration.summary.finalCopyAllFirst",
  option: "migration.summary.finalCopyAllOption",
  hidden_change: "migration.summary.finalCopyAllHidden",
  check_failed: "migration.summary.finalCopyAllCheckFailed",
  not_compared: "migration.summary.finalCopyAllNotCompared",
};

/** Whether the copy the pre-copy used is more than a day old: a new one makes the stop shorter. */
export function copyIsOld(m: Pick<MigrationDetail, "precopy">, now: number): boolean {
  const at = m.precopy?.copy_time ?? m.precopy?.finished_at;
  return Boolean(at) && now - Date.parse(at!) > 24 * 3600 * 1000;
}

/** The switch summary, in order (contract, "Central sequence", phase C). */
export function summaryLines(m: MigrationDetail, ctx: SummaryContext, now: number): Line[] {
  const p = { stack: ctx.stack, from: ctx.from, to: ctx.to };
  const lines: Line[] = [];
  if (m.checks.some((r) => r.check === "recreate" && r.outcome === "updates_suspended")) lines.push({ key: "migration.summary.pauseUpdates", params: p });
  lines.push({ key: "migration.summary.stop", params: p });
  const copyAt = m.precopy?.copy_time ?? m.precopy?.finished_at ?? null;
  if (m.final_full_check) {
    lines.push({ key: FULL_CHECK_LINES[m.final_full_check] ?? "migration.summary.finalCopyAll", params: p });
  } else if (copyAt && copyIsOld(m, now)) {
    lines.push({ key: "migration.summary.finalCopyOld", params: { ...p, date: ctx.date(copyAt) } });
  } else lines.push({ key: "migration.summary.finalCopy", params: p });
  // This step reads every file on the new node, however little changed: with a lot of data it is
  // the longest part of the stop, and the limit does not count it.
  const took = precopyDataMs(m);
  if (took !== null && ctx.duration) lines.push({ key: "migration.summary.restoreEstimate", params: { ...p, duration: ctx.duration(took) } });
  else lines.push({ key: "migration.summary.restore", params: p });
  // The central fills `addresses` at the end of the switch: before it, the checks say what is probed.
  const probed = probedAddresses(m);
  const ips = m.addresses?.macvlan.length ? m.addresses.macvlan.map((x) => x.ip) : probed.ips;
  if (ips.length) lines.push({ key: "migration.summary.addressProbe", params: { ...p, ips: ips.join(", ") } });
  else if (probed.networks.length) lines.push({ key: "migration.summary.addressProbeNetworks", params: { ...p, networks: probed.networks.join(", ") } });
  const byAgent = m.route === "portainer_move" && m.route_reason === "insists_on_download";
  const create = byAgent ? "createMoveAgent" : m.route === "portainer_move" ? "createMove" : m.route === "portainer" || m.route === null ? "create" : "createAgent";
  lines.push({ key: `migration.summary.${create}`, params: p });
  for (const [network, iface] of Object.entries(m.choices.macvlan_parents ?? {})) {
    lines.push({ key: "migration.summary.createMacvlan", params: { ...p, network, iface } });
  }
  lines.push({ key: "migration.summary.health", params: p });
  lines.push({ key: "migration.summary.catalog", params: p });
  lines.push({ key: "migration.summary.keepOld", params: p });
  lines.push({ key: "migration.summary.rollback", params: p });
  if (m.max_downtime_minutes !== null && m.max_downtime_minutes !== undefined) {
    lines.push({ key: "migration.summary.maxDowntime", params: { ...p, minutes: m.max_downtime_minutes } });
  }
  return lines;
}

/** The reverse-proxy reminder (C7): addresses when both are known, else node names; the
 * macvlan addresses that moved with the stack; or nothing to change. */
export function reminderLines(m: Pick<MigrationDetail, "addresses">, ctx: { from: string; to: string }): Line[] {
  const a = m.addresses;
  const lines: Line[] = [];
  if (a?.ports.length) {
    if (a.old_address && a.new_address) lines.push({ key: "migration.proxy.reminder", params: { old: a.old_address, new: a.new_address } });
    else lines.push({ key: "migration.proxy.reminderNodes", params: { from: ctx.from, to: ctx.to } });
  }
  if (a?.macvlan.length) lines.push({ key: "migration.proxy.macvlan", params: { ips: a.macvlan.map((x) => x.ip).join(", ") } });
  if (!lines.length) lines.push({ key: "migration.proxy.noPorts", params: {} });
  return lines;
}

export type Tone = "neutral" | "success" | "warning" | "danger" | "info";

/** Badge tone of a migration state (the badge always carries the text too). */
export function stateTone(state: string, failure?: string | null): Tone {
  // Back on the old node, but the stack did not start well there.
  if (state === "returned" && failure) return "danger";
  if (state === "closed" || state === "returned") return "success";
  // Nothing goes on by itself from here: the user has to act.
  if (state === "pending_confirmation") return "warning";
  if (state === "failed" || state === "rollback_failed") return "danger";
  if (state === "rolled_back" || state === "cancelled") return "warning";
  if (RUNNING_STATES.includes(state)) return "info";
  return "neutral";
}

/** A migration that waits for the confirmation for 7 days or more gets the warning tone. */
export const waitingLong = (m: { state: string; waiting_days: number | null }): boolean =>
  m.state === "pending_confirmation" && (m.waiting_days ?? 0) >= 7;

/** Text key of a child or stretch operation type (Activity and the migration page). */
export function migrationTypeKey(type: string): string | null {
  if ((MIGRATION_PARENT_TYPES as readonly string[]).includes(type)) return `activity.types.${type.replace(".", "_")}`;
  if ((MIGRATION_CHILD_TYPES as readonly string[]).includes(type)) return `migration.childTypes.${type.replaceAll(".", "_")}`;
  return null;
}
