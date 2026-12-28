// Migration pages with invented data, one example per state a user can meet. Used by the
// browser test (`ui.spec.ts`: the real central has one engine, so no migration can run there; only
// the detail of these ids is answered here), by the screenshot tool (`migration-shots.ts`) and
// by the unit test that renders every example (`src/__tests__/migration-examples.test.ts`).
//
// The shapes are the central's, not the web's idea of them: `MigrationService.detail()`,
// `migration/checks.py` (`build`) and `migration/plan.py` (`can_flags`). In particular a queued
// operation has the stored state "pending", `progress` has only a percent, and a failed node check
// names the node as "origin" or "arrival".
import type { MigrationCan, MigrationCheckRow, MigrationChild, MigrationDetail, MigrationStep, MigrationSummary } from "../src/lib/migrations";

export const uid = (n: number) => `0190a0b2-0000-7000-8000-${String(n).padStart(12, "0")}`;
export const FROM = { id: uid(1), name: "node-example-1" };
export const TO = { id: uid(2), name: "node-example-2" };
export const STACK = { id: uid(103), name: "notes" };

const GB = 1e9;
const MB = 1e6;
const MIN = 60_000;
const DAY = 24 * 60 * MIN;

const CAN_NONE: MigrationCan = {
  cancel: false,
  precopy: false,
  switch: false,
  confirm: false,
  return: false,
  start_origin: false,
  arrival_stop: false,
  remove_prepared: false,
  close: false,
  retry: false,
  retry_cleanup: false,
  portainer_retry: false,
  check: false,
  edit_choices: false,
};
const can = (...flags: (keyof MigrationCan)[]): MigrationCan => ({ ...CAN_NONE, ...Object.fromEntries(flags.map((f) => [f, true])) });

const row = (check: string, outcome: string, level: MigrationCheckRow["level"], params: Record<string, unknown> = {}, changed = false): MigrationCheckRow => ({
  check,
  outcome,
  level,
  params,
  changed,
});

const IMAGE = "registry.example.test/notes-export:3";
const PORTS = [
  { port: 8080, protocol: "tcp" },
  { port: 8443, protocol: "tcp" },
];

/** What a healthy pair of nodes gives: a locally built image and a database to accept. */
const YELLOW = (now: number) => [
  row("copy_source", "database_old", "yellow", { date: new Date(now - 2 * DAY).toISOString() }),
  row("images", "copy", "yellow", { items: [{ reference: IMAGE, size: 214 * MB, services: ["notes-export-1"] }] }),
];
const GREEN = [
  row("binds", "create", "green", { items: ["/srv/notes/config"] }),
  row("disk", "enough", "green", { items: ["notes_data", "notes_db", "/srv/notes/config", IMAGE], free: 412 * GB, need: 1.7 * GB, margin: 1.24 * GB }),
  row("images", "pullable", "green", { items: ["registry.example.test/notes:4.2", "postgres:18"] }),
  row("items", "excluded_copied", "green", { items: ["notes_cache"] }),
  row("networks", "create", "green", { items: ["proxy-example"] }),
  row("ports", "free", "green"),
];
const ACCEPTED = ["copy_source.database_old", "images.copy"];

const PREPARED = {
  containers: [],
  volumes: ["notes_cache", "notes_data", "notes_db"],
  networks: ["proxy-example"],
  images: [IMAGE],
  binds: ["/srv/notes/config"],
  portainer_stack: false,
};
const ADDRESSES = { old_address: "192.0.2.10", new_address: "192.0.2.20", ports: PORTS, macvlan: [] };
const LEFT = {
  node_id: FROM.id,
  node_name: FROM.name,
  containers: ["notes-app-1", "notes-db-1", "notes-export-1"],
  volumes: [
    { name: "notes_cache", size: 88 * MB },
    { name: "notes_data", size: 1.21 * GB },
    { name: "notes_db", size: 412 * MB },
  ],
  binds: ["/srv/notes/config"],
  kept: [],
};

const PRECOPY_STEPS = ["recheck", "prepare", "source", "data", "images", "close"];
const SWITCH_STEPS = ["recheck", "definition", "stop", "final_copy", "data", "address_probe", "recreate", "health", "switch", "close", "rollback"];
const RETURN_STEPS = ["recheck", "stop_new", "copy", "data", "switch_back", "start_old", "close", "rollback"];
const CLEANUP_STEPS = ["recheck", "portainer", "remove", "close"];

/** Steps up to `current` done (20 s each), `current` in `state`, the rest pending. */
function steps(names: string[], current: string, state: string, end: number, message: string | null = null, rest = "pending"): MigrationStep[] {
  const at = names.indexOf(current);
  return names.map((name, i) => {
    const start = end - (at - i + 1) * 20_000;
    if (i > at) return { name, state: rest, started_at: null, finished_at: null, message: null };
    return {
      name,
      state: i === at ? state : "done",
      started_at: new Date(start).toISOString(),
      finished_at: i === at && state === "running" ? null : new Date(start + 20_000).toISOString(),
      message: i === at ? message : null,
    };
  });
}

let next = 700;
const child = (type: string, state: string, node: { id: string }, patch: Partial<MigrationChild> = {}): MigrationChild => ({
  id: uid(next++),
  type,
  state,
  node_id: node.id,
  step: null,
  progress: null,
  failure_reason: null,
  ...patch,
});
const progress = (percent: number) => ({ percent, bytes_done: null, total_bytes: null }) as unknown as MigrationChild["progress"];

export const EXAMPLES = [
  "checking",
  "checks_blocked",
  "checks_accepted",
  "precopying",
  "ready_to_switch",
  "switching",
  "waiting_portainer",
  "rolling_back",
  "rolled_back",
  "rollback_failed",
  "waiting",
  "waiting_long",
  "returning",
  "returned",
  "cleaning",
  "cleanup_failed",
  "closed",
  "precopy_failed",
  "cancelled",
  "rolled_back_unhealthy",
  "return_undone",
  "arrival_down",
  "arrival_lost",
  "returned_lost",
] as const;
export type Example = (typeof EXAMPLES)[number];

export const exampleId = (name: Example) => uid(900 + EXAMPLES.indexOf(name));

/** The answer of `GET /migrations/{id}` for one example, with times relative to `now`. */
export function example(name: Example, now: number): MigrationDetail {
  next = 700 + EXAMPLES.indexOf(name) * 10;
  const ago = (ms: number) => new Date(now - ms).toISOString();
  const base: MigrationDetail = {
    id: exampleId(name),
    stack_id: STACK.id,
    stack_name: STACK.name,
    from_node_id: FROM.id,
    from_node_name: FROM.name,
    to_node_id: TO.id,
    to_node_name: TO.name,
    state: "ready",
    created_at: ago(20 * MIN),
    updated_at: ago(MIN),
    switched_at: null,
    waiting_days: null,
    failure_reason: null,
    checks: [...YELLOW(now), ...GREEN],
    checks_pending: false,
    checked_at: ago(4 * MIN),
    choices: { accepted: ACCEPTED, macvlan_parents: {} },
    precopy: null,
    final_full_check: null,
    operation_id: null,
    steps: [],
    children: [child("migration.source.check", "succeeded", FROM), child("migration.check", "succeeded", TO)],
    stopped_at: null,
    downtime_ms: null,
    max_downtime_minutes: 30,
    failure_step: null,
    route: "portainer",
    route_reason: null,
    addresses: null,
    left: null,
    prepared: null,
    can: CAN_NONE,
    confirmed_by: null,
    confirmed_at: null,
    retry_of: null,
    expires_at: null,
  };
  const precopied: Partial<MigrationDetail> = {
    precopy: { copy_id: uid(501), copy_time: ago(2 * DAY), hot: false, finished_at: ago(3 * MIN), duration_ms: 212_000 },
    prepared: PREPARED,
    operation_id: uid(601),
  };
  const switched: Partial<MigrationDetail> = {
    ...precopied,
    operation_id: uid(602),
    switched_at: ago(35 * MIN),
    stopped_at: ago(38 * MIN),
    downtime_ms: 161_000,
    waiting_days: 0,
    addresses: ADDRESSES,
    left: LEFT,
    steps: steps(SWITCH_STEPS, "close", "done", now - 35 * MIN, null, "skipped"),
  };
  const patch: Record<Example, () => Partial<MigrationDetail>> = {
    checking: () => ({
      state: "checking",
      checks: [],
      checks_pending: true,
      checked_at: null,
      choices: { accepted: [], macvlan_parents: {} },
      children: [child("migration.source.check", "running", FROM), child("migration.check", "pending", TO)],
      can: can("cancel"),
    }),
    checks_blocked: () => ({
      checks: [
        row("macvlan", "parent_missing", "red", { items: [{ network: "lan-example", parent: "eth1", candidates: ["enp2s0", "enp3s0"] }] }),
        row("ports", "taken", "red", { items: [{ port: 8080, protocol: "tcp", holder: "container_running", container: "wiki-web-1" }, { port: 8443, protocol: "tcp", holder: "listener" }] }),
        ...YELLOW(now),
        ...GREEN.filter((r) => r.check !== "ports"),
      ],
      choices: { accepted: ["images.copy"], macvlan_parents: {} },
      can: can("cancel", "precopy", "check", "edit_choices"),
      expires_at: new Date(now + DAY).toISOString(),
    }),
    checks_accepted: () => ({ can: can("cancel", "precopy", "check", "edit_choices"), expires_at: new Date(now + DAY).toISOString() }),
    precopying: () => ({
      state: "precopying",
      operation_id: uid(601),
      prepared: { ...PREPARED, images: [] },
      steps: steps(PRECOPY_STEPS, "data", "running", now),
      children: [
        child("restore.network.create", "succeeded", TO),
        child("restore.volume.create", "succeeded", TO),
        child("restore.data", "running", TO, { step: "data", progress: progress(64) }),
      ],
      can: can("cancel"),
    }),
    ready_to_switch: () => ({
      state: "precopied",
      ...precopied,
      steps: steps(PRECOPY_STEPS, "close", "done", now - 3 * MIN),
      children: [child("restore.data", "succeeded", TO), child("image.export", "succeeded", FROM), child("image.import", "succeeded", TO)],
      can: can("cancel", "precopy", "switch", "check", "edit_choices"),
      expires_at: new Date(now + 30 * DAY).toISOString(),
    }),
    switching: () => ({
      state: "switching",
      ...precopied,
      operation_id: uid(602),
      stopped_at: ago(48_000),
      downtime_ms: 48_000,
      steps: steps(SWITCH_STEPS, "final_copy", "running", now),
      children: [child("stack.stop", "succeeded", FROM), child("migration.copy", "running", FROM, { step: "final_copy", progress: progress(37) })],
      can: can("cancel"),
    }),
    waiting_portainer: () => ({
      state: "switching",
      ...precopied,
      operation_id: uid(602),
      stopped_at: ago(6 * MIN),
      downtime_ms: 6 * MIN,
      steps: steps(SWITCH_STEPS, "recreate", "running", now),
      children: [child("stack.stop", "succeeded", FROM), child("migration.copy", "succeeded", FROM), child("restore.data", "succeeded", TO)],
      can: can("cancel", "portainer_retry"),
    }),
    rolling_back: () => ({
      state: "rolling_back",
      ...precopied,
      operation_id: uid(602),
      stopped_at: ago(4 * MIN),
      downtime_ms: 4 * MIN,
      failure_step: "health",
      failure_reason: "not_healthy",
      steps: steps(SWITCH_STEPS, "health", "failed", now - 10_000).map((s) => (s.name === "rollback" ? { ...s, state: "running", started_at: ago(9_000) } : s)),
      children: [child("stack.start", "failed", TO, { failure_reason: "not_healthy" }), child("stack.stop", "running", TO)],
    }),
    rolled_back: () => ({
      state: "rolled_back",
      ...precopied,
      operation_id: uid(602),
      stopped_at: ago(9 * MIN),
      downtime_ms: 292_000,
      failure_step: "health",
      failure_reason: "not_healthy",
      steps: steps(SWITCH_STEPS, "health", "failed", now - 5 * MIN, null, "skipped").map((s) =>
        s.name === "rollback" ? { ...s, state: "failed", message: "not_healthy", started_at: ago(5 * MIN), finished_at: ago(4 * MIN) } : s,
      ),
      children: [
        child("stack.start", "failed", TO, { failure_reason: "not_healthy" }),
        child("stack.stop", "succeeded", TO),
        child("stack.remove", "succeeded", TO),
        child("stack.start", "succeeded", FROM),
      ],
      can: can("cancel", "precopy", "switch", "remove_prepared", "check", "edit_choices"),
      expires_at: new Date(now + 30 * DAY).toISOString(),
    }),
    rollback_failed: () => ({
      state: "rollback_failed",
      ...precopied,
      operation_id: uid(602),
      stopped_at: ago(14 * MIN),
      failure_step: "health",
      failure_reason: "rollback_blocked",
      blocked_by: "arrival_stop_failed",
      steps: steps(SWITCH_STEPS, "health", "failed", now - 8 * MIN, null, "skipped").map((s) =>
        s.name === "rollback" ? { ...s, state: "failed", message: "rollback_blocked", started_at: ago(8 * MIN), finished_at: ago(7 * MIN) } : s,
      ),
      children: [
        child("stack.stop", "succeeded", FROM),
        child("stack.start", "failed", TO, { failure_reason: "not_healthy" }),
        child("stack.stop", "failed", TO, { failure_reason: "timed_out" }),
      ],
      can: can("start_origin", "arrival_stop"),
    }),
    waiting: () => ({ state: "pending_confirmation", ...switched, can: can("confirm", "return") }),
    waiting_long: () => ({
      state: "pending_confirmation",
      ...switched,
      switched_at: ago(9 * DAY),
      waiting_days: 9,
      addresses: { old_address: null, new_address: "192.0.2.20", ports: PORTS, macvlan: [{ network: "lan-example", ip: "198.51.100.40" }] },
      failure_step: "recheck",
      failure_reason: "origin_unreachable",
      can: can("confirm", "return", "close"),
    }),
    returning: () => ({
      state: "returning",
      ...switched,
      left: null,
      operation_id: uid(603),
      steps: steps(RETURN_STEPS, "copy", "running", now),
      children: [child("stack.stop", "succeeded", TO), child("migration.copy", "running", TO, { step: "copy", progress: progress(22) })],
    }),
    returned: () => ({
      state: "returned",
      ...switched,
      left: null,
      waiting_days: null,
      operation_id: uid(603),
      prepared: { ...PREPARED, containers: ["compose:notes"], portainer_stack: true },
      origin_healthy: true,
      origin_data: "returned",
      return_copy: { copy_id: uid(502), copy_time: ago(3 * MIN) },
      steps: steps(RETURN_STEPS, "close", "done", now - MIN, null, "skipped"),
      children: [child("stack.stop", "succeeded", TO), child("migration.copy", "succeeded", TO), child("restore.data", "succeeded", FROM), child("stack.start", "succeeded", FROM)],
      can: can("remove_prepared", "retry"),
    }),
    cleaning: () => ({
      state: "cleaning",
      ...switched,
      waiting_days: null,
      operation_id: uid(604),
      confirmed_by: uid(901),
      confirmed_at: ago(30_000),
      steps: steps(CLEANUP_STEPS, "remove", "running", now),
      children: [child("stack.remove", "running", FROM, { step: "remove" })],
    }),
    cleanup_failed: () => ({
      state: "cleaning",
      ...switched,
      waiting_days: null,
      operation_id: uid(604),
      confirmed_by: uid(901),
      confirmed_at: ago(12 * MIN),
      failure_step: "recheck",
      failure_reason: "remnant_running",
      steps: steps(CLEANUP_STEPS, "recheck", "failed", now - 10 * MIN, "remnant_running", "skipped"),
      children: [],
      can: can("retry_cleanup"),
    }),
    closed: () => ({
      state: "closed",
      ...switched,
      waiting_days: null,
      operation_id: uid(604),
      confirmed_by: uid(901),
      confirmed_at: ago(10 * MIN),
      left: {
        ...LEFT,
        kept: [
          { kind: "bind", name: "/srv/notes/config", reason: "bind" },
          { kind: "network", name: "proxy-example", reason: "external_network" },
          { kind: "image", name: IMAGE, reason: "image" },
        ],
      },
      steps: steps(CLEANUP_STEPS, "close", "done", now - 9 * MIN),
      children: [child("stack.remove", "succeeded", FROM)],
    }),
    precopy_failed: () => ({
      state: "failed",
      operation_id: uid(601),
      prepared: { ...PREPARED, images: [] },
      failure_step: "images",
      failure_reason: "image_failed",
      steps: steps(PRECOPY_STEPS, "images", "failed", now - 2 * MIN, "image_failed", "skipped"),
      children: [child("restore.data", "succeeded", TO), child("image.export", "failed", FROM, { failure_reason: "stream" })],
      can: can("remove_prepared", "retry"),
    }),
    cancelled: () => ({
      state: "cancelled",
      ...precopied,
      operation_id: uid(601),
      failure_reason: "cancelled",
      steps: steps(PRECOPY_STEPS, "close", "done", now - 9 * MIN),
      children: [],
      can: can("remove_prepared", "retry"),
    }),
    rolled_back_unhealthy: () => ({
      ...patch.rolled_back(),
      origin_healthy: false,
      children: [child("stack.start", "failed", TO, { failure_reason: "not_healthy" }), child("stack.stop", "succeeded", TO), child("stack.remove", "succeeded", TO), child("stack.start", "failed", FROM, { failure_reason: "not_healthy" })],
      can: can("start_origin"),
      expires_at: null,
    }),
    return_undone: () => ({
      state: "pending_confirmation",
      ...switched,
      operation_id: uid(603),
      arrival_healthy: true,
      origin_data: "partial",
      return_copy: { copy_id: uid(502), copy_time: ago(8 * MIN) },
      failure_step: "data",
      failure_reason: "return_data_failed",
      steps: steps(RETURN_STEPS, "data", "failed", now - 4 * MIN, "return_data_failed", "skipped").map((s) => (s.name === "rollback" ? { ...s, state: "done", started_at: ago(4 * MIN), finished_at: ago(3 * MIN) } : s)),
      children: [child("stack.stop", "succeeded", TO), child("migration.copy", "succeeded", TO), child("restore.data", "failed", FROM, { failure_reason: "restic" }), child("stack.start", "succeeded", TO)],
      can: can("confirm", "return"),
    }),
    arrival_down: () => ({
      state: "pending_confirmation",
      ...switched,
      operation_id: uid(603),
      arrival_healthy: false,
      failure_step: "stop_new",
      failure_reason: "return_stop_unknown",
      steps: steps(RETURN_STEPS, "stop_new", "failed", now - 4 * MIN, "return_stop_unknown", "skipped"),
      children: [],
      can: can("return", "start_new"),
    }),
    arrival_lost: () => ({ state: "pending_confirmation", ...switched, switched_at: ago(3 * DAY), waiting_days: 3, can: can("return_lost") }),
    returned_lost: () => ({
      state: "returned",
      ...switched,
      switched_at: ago(3 * DAY),
      left: null,
      waiting_days: null,
      operation_id: uid(603),
      origin_healthy: true,
      origin_data: null,
      prepared: { ...PREPARED, containers: ["compose:notes"], portainer_stack: true },
      steps: steps(RETURN_STEPS, "close", "done", now - MIN, null, "skipped").map((s) => (["stop_new", "copy", "data"].includes(s.name) ? { ...s, state: "skipped", started_at: null, finished_at: null } : s)),
      children: [child("stack.start", "succeeded", FROM)],
      can: can("retry"),
    }),
  };
  return { ...base, ...patch[name]() };
}

export const EXAMPLE_BY_ID = new Map(EXAMPLES.map((name) => [exampleId(name), name]));

export function summary(m: MigrationDetail): MigrationSummary {
  const { id, stack_id, stack_name, from_node_id, from_node_name, to_node_id, to_node_name } = m;
  const { state, created_at, updated_at, switched_at, waiting_days, failure_reason } = m;
  return { id, stack_id, stack_name, from_node_id, from_node_name, to_node_id, to_node_name, state, created_at, updated_at, switched_at, waiting_days, failure_reason };
}
