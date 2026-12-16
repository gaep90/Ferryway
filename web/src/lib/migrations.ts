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
  nodes: ["unreachable", "no_portainer", "revoked", "same_node", "portainer_down"],
  agent: ["too_old"],
  stack_busy: ["migration_open", "restore_open", "backup_unknown", "destination_change", "backup_waiting"],
  stack_running: ["not_running"],
  repository: ["missing", "password_mismatch", "unreachable", "none", "check_failed"],
  copy_source: ["recent", "hot", "database_old", "database_none", "items_not_in_copy"],
  items: ["nothing", "excluded_copied"],
  ports: ["taken", "address_missing", "stopped_container", "not_available", "undeclared", "free"],
  networks: ["conflict", "subnet_overlap", "labels_differ", "create", "same"],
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
  images: ["unavailable", "changed_locally", "tag_in_use", "copy", "tag_moved", "tag_exists", "pullable", "present"],
  architecture: ["different"],
  disk: ["short", "unknown", "enough"],
  names: ["taken", "earlier_attempt", "own", "reusable"],
  binds: ["not_empty", "file_bind", "unsupported", "earlier_attempt", "system_missing", "create", "own"],
  recreate: ["unsafe_setting", "stack_exists", "agent_route", "definition_docker", "definition_drift"],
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
}

export interface MigrationDetail extends MigrationSummary {
  checks: MigrationCheckRow[];
  checks_pending: boolean;
  checked_at: string | null;
  choices: MigrationChoices;
  precopy: { copy_id: string | null; copy_time: string | null; hot: boolean; finished_at: string | null; duration_ms: number | null } | null;
  operation_id: string | null;
  steps: MigrationStep[];
  children: MigrationChild[];
  stopped_at: string | null;
  downtime_ms: number | null;
  max_downtime_minutes: number | null;
  failure_step: string | null;
  route: "portainer" | "agent_compose" | "agent_description" | null;
  route_reason: string | null;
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
}

export interface MigrationTargets {
  migratable: { ok: boolean; reason: string | null };
  targets: MigrationTarget[];
}

/** Reasons a node cannot receive a stack, and why a stack cannot be migrated. */
export const TARGET_REASONS = ["not_connected", "no_portainer", "revoked", "agent_too_old", "architecture"] as const;
export const NOT_MIGRATABLE_REASONS = ["no_portainer", "no_definition", "missing", "migration_open"] as const;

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
  "portainer_unavailable",
  "not_healthy",
  "rollback_blocked",
  "portainer_deploy_unknown",
  "origin_not_healthy",
  "precopy_failed",
  "arrival_changed",
  "image_failed",
  "node_revoked",
  "stack_deleted",
  "remnant_running",
  "queue_expired",
  "expired",
] as const;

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
  create: (stackId: string, targetNodeId: string) =>
    request<{ migration_id: string }>("POST", "/migrations", { body: { stack_id: stackId, target_node_id: targetNodeId } }),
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
  confirm: (id: string, name: string, totp: string) => request<unknown>("POST", path(id, "confirm"), { body: { name }, totp }),
  close: (id: string, name: string, totp: string) => request<MigrationDetail>("POST", path(id, "close"), { body: { name }, totp }),
  retryCleanup: (id: string) => request<unknown>("POST", path(id, "retry-cleanup")),
  startOrigin: (id: string, name: string, totp: string) => request<unknown>("POST", path(id, "start-origin"), { body: { name }, totp }),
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
  if (RUNNING_STATES.includes(m.state) || m.checks_pending) return true;
  if (m.steps.some((s) => s.state === "running")) return true;
  return m.children.some((c) => ["waiting", "sent", "running"].includes(c.state));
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
      if (["definition", "stop", "final_copy", "address_probe", "recreate", "health", "switch", "rollback"].includes(s)) {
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
  fmt: { bytes: (n: number) => string; date: (s: string) => string },
): Record<string, string | number> {
  const out: Record<string, string | number> = { ...ctx, items: "", date: "", reason: "", free: "", need: "", margin: "" };
  for (const [k, v] of Object.entries(row.params ?? {})) {
    if (Array.isArray(v)) out[k] = v.map(itemText).filter(Boolean).join(", ");
    else if (typeof v === "number") out[k] = BYTE_PARAMS.includes(k) ? fmt.bytes(v) : v;
    else if (k === "date" && typeof v === "string") out[k] = fmt.date(v);
    else out[k] = v === null || v === undefined ? "" : String(v);
  }
  return out;
}

type Line = { key: string; params: Record<string, string | number> };

/** The switch summary, in order (contract, "Central sequence", phase C). */
export function summaryLines(m: MigrationDetail, ctx: { stack: string; from: string; to: string; date: (s: string) => string }, now: number): Line[] {
  const p = { stack: ctx.stack, from: ctx.from, to: ctx.to };
  const lines: Line[] = [{ key: "migration.summary.stop", params: p }];
  const copyAt = m.precopy?.copy_time ?? m.precopy?.finished_at ?? null;
  if (copyAt && now - Date.parse(copyAt) > 24 * 3600 * 1000) {
    lines.push({ key: "migration.summary.finalCopyOld", params: { ...p, date: ctx.date(copyAt) } });
  } else lines.push({ key: "migration.summary.finalCopy", params: p });
  lines.push({ key: "migration.summary.restore", params: p });
  if (m.addresses?.macvlan.length) {
    lines.push({ key: "migration.summary.addressProbe", params: { ...p, ips: m.addresses.macvlan.map((x) => x.ip).join(", ") } });
  }
  lines.push({ key: m.route === "portainer" || m.route === null ? "migration.summary.create" : "migration.summary.createAgent", params: p });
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
export function stateTone(state: string): Tone {
  if (state === "closed" || state === "returned" || state === "pending_confirmation") return "success";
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
