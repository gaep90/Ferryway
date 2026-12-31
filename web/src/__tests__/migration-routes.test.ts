// The migration routes between Docker and Portainer nodes (docs/dev/phase2-portainer-design.md,
// part 1): the choice of the node, the check rows with what is lost, Git updates paused and put
// back, the route where Portainer moves its own stack, an old copy that runs again.
import { flushPromises, type VueWrapper } from "@vue/test-utils";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Component } from "vue";
import en from "@/i18n/locales/en";
import it_ from "@/i18n/locales/it";
import { phaseOf, summaryLines, type GitUpdates, type MigrationDetail } from "@/lib/migrations";
import { statusOf } from "@/lib/migrationStatus";
import type { RestoreDetail, StackClaim } from "@/lib/restores";
import { useAuthStore } from "@/stores/auth";
import MigrationTargetView from "@/views/MigrationTargetView.vue";
import MigrationView from "@/views/MigrationView.vue";
import RestoreProgressView from "@/views/RestoreProgressView.vue";
import StackDetailView from "@/views/StackDetailView.vue";
import { ADMIN, mockApi, mountApp, OBSERVER } from "./helpers";
import { MIG, migration, NO_CAN, NODE_A, NODE_B, NODE_C, row, STACK, TARGETS } from "./migration-fixtures";
import { COMPOSE_DETAIL } from "./stack-fixtures";

const T0 = Date.parse("2026-12-23T10:00:00Z");
const RESTORE = "0190a0b2-0000-7000-8000-0000000000d1";
const names = { from: "node-example-a", to: "node-example-b", stack: "app-example" };
const fmt = { date: (s: string) => s, duration: (ms: number) => `${ms} ms` };
const PENDING: GitUpdates = { state: "restore_pending", kinds: ["webhook"] };
const CLAIMS = `GET /stacks/${STACK}/claims`;

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval", "Date"], now: T0 });
});
afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

const get = (w: VueWrapper, id: string) => w.get(`[data-testid="${id}"]`);
const has = (w: VueWrapper, id: string) => w.find(`[data-testid="${id}"]`).exists();
async function mountAs(component: Component, path: string, user: typeof ADMIN | typeof OBSERVER = ADMIN, locale: "en" | "it" = "en") {
  const { wrapper } = await mountApp(component, { path, locale });
  useAuthStore().setUser(user);
  await flushPromises();
  return wrapper;
}
async function show(detail: MigrationDetail, extra: Parameters<typeof mockApi>[0] = {}, user: typeof ADMIN | typeof OBSERVER = ADMIN, locale: "en" | "it" = "en") {
  const calls = mockApi({ [`GET /migrations/${MIG}`]: { body: detail }, ...extra });
  return { w: await mountAs(MigrationView, `/migrations/${MIG}`, user, locale), calls };
}

describe("choice of the arrival node", () => {
  const node = (name: string, patch: object) => ({ ...TARGETS.targets[0]!, node_id: name, name, ...patch });
  const answer = {
    migratable: { ok: true, reason: null },
    targets: [
      node("moves", { route: "portainer_move" }),
      node("creates", { route: "portainer" }),
      node("docker", { node_id: NODE_C, portainer: null, route: "agent" }),
      node("silent", { route: "portainer", eligible: false, reason: "portainer_down" }),
    ],
  };

  it("offers a Docker node and says who creates the stack on each", async () => {
    const calls = mockApi({
      [`GET /stacks/${STACK}`]: { body: { ...COMPOSE_DETAIL, migration: null } },
      "GET /migrations/targets": { body: answer },
      "POST /migrations": { status: 201, body: { migration_id: MIG } },
    });
    const w = await mountAs(MigrationTargetView, `/stacks/${STACK}/migrate`);
    expect(get(w, "target-route-moves").text()).toBe("Portainer moves the stack there.");
    expect(get(w, "target-route-creates").text()).toBe("Portainer creates the stack there.");
    expect(get(w, "target-route-docker").text()).toBe("Ferryway's agent creates the stack there.");
    expect(get(w, "target-card-docker").text()).not.toContain("Portainer");
    expect(get(w, "target-silent").attributes("disabled")).toBeDefined();
    expect(get(w, "target-reason-silent").text()).toBe("Its Portainer does not answer. Bring it back, then reload the page.");
    expect(has(w, "target-route-silent")).toBe(false);
    await get(w, "target-docker").setValue(true);
    await get(w, "migration-target-submit").trigger("click");
    await flushPromises();
    expect(calls.find("POST", "/migrations")[0]!.body).toEqual({ stack_id: STACK, target_node_id: NODE_C, images_from: "old_node" });
    w.unmount();
  });
});

describe("check rows of the routes", () => {
  const ROUTES = readFileSync(resolve(process.cwd(), "../central/src/ferryway_central/migration/routes.py"), "utf-8");

  it("has a name in both languages for everything that can be lost", () => {
    const lost = [...ROUTES.slice(ROUTES.indexOf("def lost(")).matchAll(/^\s+\("([a-z]+)", record/gm)].map((m) => m[1]!);
    expect(lost).toEqual(["git", "webhook", "updates", "access"]);
    for (const catalog of [en, it_]) {
      const texts = (catalog.migration as { portainerLost?: { items: Record<string, string> } }).portainerLost?.items ?? {};
      expect(Object.keys(texts).sort()).toEqual([...lost].sort());
    }
  });

  it("lists what is lost, and nothing when nothing is", async () => {
    const all = { items: ["git", "webhook", "updates", "access"] };
    const checks = [row("recreate", "portainer_new_stack", "yellow", all), row("recreate", "updates_suspended", "green", { items: ["webhook", "updates"] })];
    let { w } = await show(migration({ checks }));
    expect(get(w, "migration-checks").text()).toContain("These are lost: the link to Git, the webhook, the automatic updates, the access rules.");
    expect(get(w, "migration-checks-green").text()).toContain("Portainer's Git updates (the webhook, the automatic updates) pause from the switch until you confirm or go back");
    w.unmount();
    ({ w } = await show(migration({ checks: [row("recreate", "leaves_portainer", "yellow", all)] }), {}, ADMIN, "it"));
    expect(get(w, "migration-checks").text()).toContain("Si perdono: il collegamento a Git, il webhook, gli aggiornamenti automatici, le regole di accesso.");
    w.unmount();
    ({ w } = await show(migration({ checks: [row("recreate", "leaves_portainer", "yellow")] })));
    expect(get(w, "migration-checks").text()).toContain("Portainer no longer manages it");
    expect(get(w, "migration-checks").text()).not.toContain("lost");
    w.unmount();
  });
});

describe("route portainer_move", () => {
  const moved = (patch: Partial<MigrationDetail> = {}) => migration({ route: "portainer_move", ...patch });

  it("says in the summary that Portainer moves the stack, and that Git updates pause first", () => {
    const paused = row("recreate", "updates_suspended", "green", { items: ["webhook"] });
    const keys = (m: MigrationDetail) => summaryLines(m, { ...names, date: (s) => s }, T0).map((l) => l.key.split(".").pop());
    expect(keys(moved({ checks: [paused] })).slice(0, 2)).toEqual(["pauseUpdates", "stop"]);
    expect(keys(moved())).toContain("createMove");
    expect(keys(moved())).not.toContain("createAgent");
    expect(keys(moved())).not.toContain("pauseUpdates");
    expect(keys(migration({ route: "portainer" }))).toContain("create");
    expect(keys(migration({ route: "agent_compose" }))).toContain("createAgent");
  });

  it("puts a migration that failed while pausing the updates at the switch", () => {
    expect(phaseOf({ state: "failed", failure_step: "updates", switched_at: null, precopy: null })).toEqual({ step: 4, stopped: true });
  });

  it("never says to delete the stack in Portainer: it is the original one", () => {
    const stuck = { state: "rollback_failed" as const, failure_reason: "rollback_blocked", blocked_by: "portainer_stack_left" };
    const move = statusOf(moved(stuck), names, fmt, T0);
    expect(move.next.map((l) => l.key.split(".").pop())).toEqual(["keepInPortainer", "startOld"]);
    expect(move.reason?.key).toBe("migration.blockedBy.portainer_stack_left_move");
    const created = statusOf(migration({ ...stuck, route: "portainer" }), names, fmt, T0);
    expect(created.next.map((l) => l.key.split(".").pop())).toEqual(["removeInPortainer", "startOld"]);
    expect(created.reason?.key).toBe("migration.blockedBy.portainer_stack_left");
  });

  it("says at the confirmation that the stack stays in Portainer", async () => {
    const left = { node_id: NODE_A, node_name: "node-example-a", containers: ["app-example-web-1"], volumes: [], binds: [], kept: [] };
    const waiting = { state: "pending_confirmation" as const, switched_at: "2026-12-23T09:00:00Z", left, can: { ...NO_CAN, confirm: true } };
    let { w } = await show(moved(waiting));
    await get(w, "migration-confirm").trigger("click");
    await flushPromises();
    expect(w.text()).toContain("In Portainer the stack stays: it is the one that runs on node-example-b.");
    expect(w.text()).not.toContain("Also the stack in Portainer");
    w.unmount();
    ({ w } = await show(migration(waiting)));
    await get(w, "migration-confirm").trigger("click");
    await flushPromises();
    expect(w.text()).toContain("Also the stack in Portainer");
    w.unmount();
  });

  it("does not list a removal from Portainer that is not done", async () => {
    const steps = [{ name: "portainer", state: "done", started_at: null, finished_at: null, message: null }];
    const { w } = await show(moved({ state: "closed", steps }));
    expect(get(w, "stretch-step-portainer").text()).toContain("Leave the stack in Portainer");
    w.unmount();
  });
});

describe("Git updates of a migration", () => {
  it("shows a put back that is pending and offers the retry to administrators", async () => {
    const m = migration({ state: "rolled_back", updates: PENDING, can: NO_CAN });
    const { w, calls } = await show(m, { [`POST /migrations/${MIG}/portainer-retry`]: { status: 202, body: { state: "retrying" } } });
    expect(get(w, "git-updates").text()).toContain("Portainer has not put them back yet");
    // This is not a switch that waits for Portainer.
    expect(has(w, "migration-waiting-portainer")).toBe(false);
    await get(w, "git-updates-retry").trigger("click");
    await flushPromises();
    expect(calls.find("POST", `/migrations/${MIG}/portainer-retry`)).toHaveLength(1);
    w.unmount();
    const { w: seen } = await show(m, {}, OBSERVER);
    expect(has(seen, "git-updates")).toBe(true);
    expect(has(seen, "git-updates-retry")).toBe(false);
    seen.unmount();
  });

  it("speaks of the stack's record when no update is paused", async () => {
    const { w } = await show(migration({ state: "closed", route: "portainer_move", updates: { state: "restore_pending", kinds: [] } }), {}, ADMIN, "it");
    expect(get(w, "git-updates").text()).toContain("Portainer mostra ancora lo stack com'era durante il passaggio");
    w.unmount();
  });

  it("says nothing while they are paused on purpose or once they are back", async () => {
    for (const state of ["suspended", "restored", "dropped"] as const) {
      const { w } = await show(migration({ state: "pending_confirmation", updates: { state, kinds: ["webhook"] } }));
      expect(has(w, "git-updates"), state).toBe(false);
      w.unmount();
    }
  });
});

const restore = (patch: Partial<RestoreDetail>): RestoreDetail => ({
  id: RESTORE,
  state: "started",
  run_state: "succeeded",
  mode: "full_stack",
  stack_id: STACK,
  stack_name: "app-example",
  copy_id: null,
  copy_time: null,
  source_node_id: NODE_A,
  target_node_id: NODE_B,
  target_node_name: "node-example-b",
  operation_id: null,
  created_at: "2026-12-23T09:00:00Z",
  items: [],
  recreate_route: null,
  route_reason: null,
  skip_safety_copy: false,
  checks: [],
  checks_pending: false,
  checked_at: null,
  step: null,
  phase: null,
  origin_action: null,
  data_written: false,
  safety_copy_id: null,
  switched_at: "2026-12-23T09:10:00Z",
  downtime_ms: null,
  failure_reason: null,
  result: {},
  steps: [],
  children: [],
  ...patch,
});
const claim = (patch: Partial<StackClaim> = {}): StackClaim => ({
  id: "c1",
  node_id: NODE_A,
  node_name: "node-example-a",
  key: "compose:app-example",
  kind: "remnant",
  restore_id: null,
  migration_id: MIG,
  origin_unreachable: false,
  detail: { containers: [{ name: "app-example-web-1", state: "exited", restart_policy: "no" }], volumes: [] },
  stopped_at: null,
  created_at: "2026-12-23T09:00:00Z",
  ...patch,
});

describe("Git updates of a restore to another node", () => {
  const RUN = `GET /restores/${RESTORE}`;
  const left = { [CLAIMS]: { body: { claims: [claim({ restore_id: RESTORE, migration_id: null })], history: [] } } };
  const paused: GitUpdates = { state: "suspended", kinds: ["webhook"] };

  it("says that the old stack's updates stay paused until it is removed", async () => {
    mockApi({ [RUN]: { body: restore({ updates: paused }) }, ...left });
    const w = await mountAs(RestoreProgressView, `/restores/${RESTORE}`);
    expect(get(w, "git-updates").text()).toBe(
      "Portainer's Git updates of the old stack stay paused, so that it does not start again on its original node. This lasts until you remove the old stack.",
    );
    expect(has(w, "git-updates-retry")).toBe(false);
    w.unmount();
  });

  it("says that they wait for the stack after a rollback that is blocked, and nothing while it runs", async () => {
    mockApi({ [RUN]: { body: restore({ run_state: "failed", switched_at: null, failure_reason: "rollback_blocked", updates: paused }) } });
    let w = await mountAs(RestoreProgressView, `/restores/${RESTORE}`);
    expect(get(w, "git-updates").text()).toContain("until the stack runs again on its original node");
    w.unmount();
    mockApi({ [RUN]: { body: restore({ run_state: "running", switched_at: null, updates: paused }) } });
    w = await mountAs(RestoreProgressView, `/restores/${RESTORE}`);
    expect(has(w, "git-updates")).toBe(false);
    w.unmount();
  });

  it("offers the retry of a pending put back and follows it after the end of the run", async () => {
    const failed = { run_state: "failed", switched_at: null, failure_reason: "updates_not_suspended" };
    const calls = mockApi({
      [RUN]: [{ body: restore({ ...failed, updates: PENDING }) }, { body: restore({ ...failed, updates: PENDING }) }, { body: restore({ ...failed, updates: { state: "restored", kinds: ["webhook"] } }) }],
      [`POST /restores/${RESTORE}/portainer-retry`]: { body: { state: "running" } },
      [CLAIMS]: { body: { claims: [], history: [] } },
    });
    const w = await mountAs(RestoreProgressView, `/restores/${RESTORE}`);
    expect(get(w, "failure").text()).toContain("Portainer did not pause the Git updates");
    expect(get(w, "git-updates").text()).toContain("Portainer has not put them back yet");
    await get(w, "git-updates-retry").trigger("click");
    await flushPromises();
    expect(calls.find("POST", `/restores/${RESTORE}/portainer-retry`)).toHaveLength(1);
    expect(calls.find("GET", `/restores/${RESTORE}`)).toHaveLength(2);
    await vi.advanceTimersByTimeAsync(12_000);
    await flushPromises();
    expect(has(w, "git-updates")).toBe(false);
    // Settled: the page stops asking.
    const asked = calls.find("GET", `/restores/${RESTORE}`).length;
    await vi.advanceTimersByTimeAsync(30_000);
    expect(calls.find("GET", `/restores/${RESTORE}`)).toHaveLength(asked);
    w.unmount();
  });
});

describe("F1: the old copy runs again", () => {
  const waiting = migration({ state: "pending_confirmation", switched_at: "2026-12-23T09:00:00Z" });
  const claims = (list: StackClaim[]) => ({ [CLAIMS]: { body: { claims: list, history: [] } } });

  it("lists what runs, or would start again, on the node it left", async () => {
    const containers = [
      { name: "app-example-web-1", state: "running", restart_policy: "no" },
      { name: "app-example-db-1", state: "exited", restart_policy: "always" },
      { name: "app-example-job-1", state: "exited", restart_policy: "no" },
    ];
    const { w } = await show(waiting, claims([claim({ detail: { containers } })]));
    const text = get(w, "migration-old-running").text();
    expect(text).toContain("node-example-a");
    expect(text).toContain("app-example-web-1, app-example-db-1");
    expect(text).not.toContain("app-example-job-1");
    w.unmount();
  });

  it("says when Ferryway stopped it again", async () => {
    const { w } = await show(waiting, claims([claim({ stopped_at: "2026-12-23T09:30:00Z" })]), ADMIN, "it");
    expect(has(w, "migration-old-running")).toBe(false);
    expect(get(w, "migration-old-stopped").text()).toContain("Ferryway l'ha fermata di nuovo");
    w.unmount();
  });

  it("does not say that it runs when the stop came after the last inventory", async () => {
    const containers = [{ name: "app-example-web-1", state: "running", restart_policy: "no" }];
    const seen = (seen_at: string) => claims([claim({ stopped_at: "2026-12-23T09:30:00Z", detail: { containers, seen_at } })]);
    let { w } = await show(waiting, seen("2026-12-23T09:29:00+00:00"));
    expect(has(w, "migration-old-running")).toBe(false);
    expect(has(w, "migration-old-stopped")).toBe(true);
    w.unmount();
    ({ w } = await show(waiting, seen("2026-12-23T09:40:00+00:00")));
    expect(has(w, "migration-old-running")).toBe(true);
    w.unmount();
  });

  it("stays quiet for a stopped copy, for another migration, and does not ask before the switch", async () => {
    const running = { containers: [{ name: "app-example-web-1", state: "running", restart_policy: "no" }] };
    let { w } = await show(waiting, claims([claim(), claim({ id: "c2", migration_id: null, detail: running }), claim({ id: "c3", kind: "reserved", detail: running })]));
    expect(has(w, "migration-old-running")).toBe(false);
    expect(has(w, "migration-old-stopped")).toBe(false);
    w.unmount();
    const before = await show(migration(), claims([claim({ detail: running })]));
    w = before.w;
    expect(before.calls.find("GET", `/stacks/${STACK}/claims`)).toHaveLength(0);
    w.unmount();
  });
});

describe("stack page: the Portainer hint", () => {
  const path = `/stacks/${COMPOSE_DETAIL.id}`;
  const page = (reason: string | null, status = 200) => ({
    [`GET ${path}`]: { body: { ...COMPOSE_DETAIL, migration: null, definition_flags: { portainer_hint: true } } },
    [`GET ${path}/claims`]: { status, body: { claims: [], history: reason ? [{ from_node_id: NODE_A, to_node_id: NODE_B, at: "2026-12-23T09:00:00Z", reason }] : [] } },
  });
  const hint = (w: VueWrapper) => w.find('[data-flag="portainer_hint"]').exists();

  it("is hidden when the stack came to its node with a migration", async () => {
    for (const [reason, status, shown] of [["migration", 200, false], ["migration_return", 200, true], ["restore", 200, true], [null, 200, true], [null, 500, true]] as const) {
      mockApi(page(reason, status));
      const w = await mountAs(StackDetailView, path);
      expect(hint(w), `${reason} ${status}`).toBe(shown);
      w.unmount();
    }
  });
});
