// The defects of the phase 2 review (22 Dec) that the user would have seen on the migration page:
// each test fails without its fix. The number is the one of the review.
import { flushPromises, type VueWrapper } from "@vue/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { AlertItem } from "@/api/alerts";
import AlertCard from "@/components/alerts/AlertCard.vue";
import MigrationBanner from "@/components/migration/MigrationBanner.vue";
import { situationOf, stateTone, summaryLines, type MigrationDetail } from "@/lib/migrations";
import { statusOf } from "@/lib/migrationStatus";
import { useAuthStore } from "@/stores/auth";
import MigrationView from "@/views/MigrationView.vue";
import { defineComponent, h } from "vue";
import { ADMIN, mockApi, mountApp } from "./helpers";
import { CHILD, MIG, migration, NO_CAN, NODE_A, NODE_B, OP, row, STACK } from "./migration-fixtures";

const T0 = Date.parse("2026-12-16T10:00:00Z");
const PRECOPY = { copy_id: null, copy_time: "2026-12-16T08:00:00Z", hot: true, finished_at: "2026-12-16T09:00:00Z", duration_ms: 900_000 };
const IDLE = { ...NO_CAN, cancel: true, precopy: true, switch: true, check: true, edit_choices: true };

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
async function submit(w: VueWrapper, id: string) {
  get(w, id).element.closest("form")!.dispatchEvent(new Event("submit"));
  await flushPromises();
}
async function show(detail: MigrationDetail, extra: object = {}, locale: "en" | "it" = "en") {
  const calls = mockApi({ [`GET /migrations/${MIG}`]: { body: detail }, ...extra });
  const { wrapper: w } = await mountApp(MigrationView, { path: `/migrations/${MIG}`, locale });
  useAuthStore().setUser(ADMIN);
  await flushPromises();
  return { w, calls };
}
const step = (name: string, state: string, seconds: number | null = null) => ({
  name,
  state,
  started_at: seconds === null ? null : new Date(T0 - seconds * 1000).toISOString(),
  finished_at: seconds === null || state === "running" ? null : new Date(T0).toISOString(),
  message: null,
});
const startOnOld = (state: string) => ({ id: CHILD, type: "stack.start", state, node_id: NODE_A, step: null, progress: null, failure_reason: state === "failed" ? "node_not_connected" : null });

describe("F34, F6: the old stack did not start again", () => {
  for (const state of ["rolled_back", "returned"] as const) {
    it(`${state}: says so and offers the start on the old node`, async () => {
      const m = migration({
        state,
        switched_at: state === "returned" ? "2026-12-15T10:00:00Z" : null,
        failure_reason: "origin_not_healthy",
        failure_step: "start_old",
        children: [startOnOld("failed")],
        can: { ...NO_CAN, start_origin: true },
      });
      const { w } = await show(m);
      expect(get(w, "migration-status").attributes("data-tone")).toBe("danger");
      expect(has(w, "migration-situation")).toBe(false);
      expect(get(w, "migration-next").text()).toContain("Press “Start the stack on node-example-a”.");
      expect(get(w, "migration-start-origin").attributes("disabled")).toBeUndefined();
      w.unmount();
    });
  }

  it("keeps on the page why that start was refused", async () => {
    const { w, calls } = await show(migration({ state: "rolled_back", failure_reason: "origin_not_healthy", origin_healthy: false, can: { ...NO_CAN, start_origin: true } }), {
      [`POST /migrations/${MIG}/start-origin`]: { status: 409, body: { detail: "arrival_unreachable", code: "arrival_unreachable" } },
    });
    await get(w, "migration-start-origin").trigger("click");
    await flushPromises();
    await get(w, "dialog-start-origin-name").setValue("app-example");
    await submit(w, "dialog-start-origin-submit");
    await get(w, "totp-input").setValue("123456");
    await submit(w, "stepup-submit");
    expect(calls.find("POST", `/migrations/${MIG}/start-origin`)).toHaveLength(1);
    // Why it was refused stays on the page, not only in a dialog that has closed.
    expect(get(w, "migration-start-refused").text()).toContain("The new node does not answer");
    w.unmount();
  });

  it("believes the central (origin_healthy) before the list of operations", async () => {
    const down = await show(migration({ state: "rolled_back", failure_reason: "not_healthy", origin_healthy: false, children: [] }));
    expect(get(down.w, "migration-status").attributes("data-tone")).toBe("danger");
    expect(has(down.w, "migration-start-origin")).toBe(false);
    down.w.unmount();
    const up = await show(migration({ state: "rolled_back", failure_reason: "not_healthy", origin_healthy: true, children: [startOnOld("failed")] }));
    expect(get(up.w, "migration-situation").text()).toBe("The stack is running on node-example-a.");
    up.w.unmount();
  });

  it("does not show the badge of a success, nor a banner that says the stack is back", async () => {
    expect(stateTone("returned")).toBe("success");
    expect(stateTone("returned", "origin_not_healthy")).toBe("danger");
    const m = migration({ state: "rolled_back", failure_reason: "not_healthy", children: [startOnOld("failed")] });
    mockApi({ [`GET /migrations/${MIG}`]: { body: m } });
    const Host = defineComponent({ render: () => h(MigrationBanner, { migration: { id: MIG, state: "rolled_back" } }) });
    const { wrapper: w } = await mountApp(Host, { path: "/" });
    await flushPromises();
    expect(get(w, "migration-banner").text()).toContain("on node-example-a the stack did not start well");
    expect(get(w, "migration-banner").text()).not.toContain("the stack is back on");
    w.unmount();
  });
});

describe("F40: where the stack is after a failed rollback", () => {
  it("does not say the old node is stopped when the outcome of that stop is what is unknown", async () => {
    const { w } = await show(migration({ state: "rollback_failed", failure_reason: "origin_stop_unknown", failure_step: "stop", can: { ...NO_CAN, start_origin: true, arrival_stop: true } }));
    expect(get(w, "migration-situation").text()).toBe("Ferryway cannot tell whether the stack is running on node-example-a. It never started on node-example-b.");
    const next = get(w, "migration-next").text();
    expect(next).toContain("Press “Start the stack on node-example-a”.");
    expect(next).not.toContain("Stop it again on node-example-b");
    w.unmount();
    const other = await show(migration({ state: "rollback_failed", failure_reason: "rollback_blocked", can: { ...NO_CAN, arrival_stop: true } }));
    expect(get(other.w, "migration-situation").text()).toContain("The stack is stopped on node-example-a. Ferryway cannot tell whether it runs on node-example-b.");
    for (const text of [get(other.w, "migration-state").text(), get(other.w, "migration-status").text()]) expect(text).not.toMatch(/both nodes/i);
    other.w.unmount();
  });

  it("says what keeps the old stack stopped, and what to do about each", () => {
    const names = { from: "node-example-a", to: "node-example-b", stack: "app-example" };
    const of = (blocked_by: string | null, failure_reason = "rollback_blocked") => {
      const m = migration({ state: "rollback_failed", failure_reason, blocked_by, can: { ...NO_CAN, start_origin: true, arrival_stop: true } });
      const s = statusOf(m, names, { date: String, duration: String }, T0);
      return [situationOf(m), s.reason?.key.split(".").pop(), ...s.next.map((l) => l.key.split(".").pop())];
    };
    expect(of("arrival_running")).toEqual(["partNew", "arrival_running", "stopAgain", "startOld"]);
    expect(of("arrival_stop_failed")).toEqual(["unsure", "arrival_stop_failed", "stopAgain", "startOld"]);
    expect(of("portainer_stack_left")).toEqual(["unsure", "portainer_stack_left", "removeInPortainer", "startOld"]);
    expect(of("portainer_deploying", "portainer_deploy_unknown")).toEqual(["unsure", "portainer_deploying", "checkPortainer", "stopAgain", "startOld"]);
    expect(of("origin_stop_unknown", "origin_stop_unknown")).toEqual(["unsureOld", "origin_stop_unknown", "startOldNow"]);
    expect(of("origin_stop_failed", "origin_stop_failed")).toEqual(["partOld", "origin_stop_failed", "startOldNow"]);
    // "Stop it again on the new node" worked: the stack is stopped on both, and can start again.
    expect(of(null)).toEqual(["down", undefined, "startOldNow"]);
  });
});

describe("F42, F48: what the switch summary announces", () => {
  const ctx = { stack: "app-example", from: "node-example-a", to: "node-example-b", date: (s: string) => s, duration: (ms: number) => `${ms / 1000} s` };

  it("says that the stop goes on after the final copy, with the time of the same step in the pre-copy", async () => {
    const m = migration({
      state: "precopied",
      precopy: PRECOPY,
      max_downtime_minutes: 30,
      steps: [step("prepare", "done", 500), step("data", "done", 480), step("close", "done", 0)],
      can: IDLE,
    });
    const { w } = await show(m);
    const text = get(w, "migration-summary").text();
    expect(text).toContain("all the data on node-example-b is read again");
    expect(text).toContain("In the pre-copy this step took 8 minutes.");
    expect(text).toContain("What comes after the final copy is not counted in this limit.");
    w.unmount();
    const estimate = (patch: Partial<MigrationDetail>) => summaryLines({ ...m, ...patch }, ctx, T0).find((l) => l.key.includes(".restore"))!;
    // After an undone switch the steps are the switch's, whose "data" is another step.
    expect(estimate({ steps: [step("stop", "done", 90), step("data", "done", 80)] }).key).toBe("migration.summary.restore");
    // The central's own measure, when it gives one, holds after an undo too.
    expect(estimate({ steps: [], precopy: { ...PRECOPY, data_ms: 60_000 } })).toMatchObject({ key: "migration.summary.restoreEstimate", params: { duration: "60 s" } });
  });

  it("announces the check of the fixed addresses before the switch, and that an answer undoes it", async () => {
    const m = migration({ state: "precopied", precopy: PRECOPY, addresses: null, checks: [row("macvlan", "addresses_kept", "green", { items: ["lan-example"] })], can: IDLE });
    const { w } = await show(m);
    const text = get(w, "migration-summary").text();
    expect(text).toContain("the stack's fixed addresses on lan-example");
    expect(text).toContain("the switch is undone");
    w.unmount();
    const known = { ...m, checks: [row("macvlan", "addresses_kept", "green", { items: [{ network: "lan-example", ips: ["192.0.2.50"] }] })] };
    expect(summaryLines(known, ctx, T0).find((l) => l.key === "migration.summary.addressProbe")?.params.ips).toBe("192.0.2.50");
    expect(summaryLines({ ...m, checks: [] }, ctx, T0).some((l) => l.key.includes("addressProbe"))).toBe(false);
  });
});

describe("F43: the stop time of an earlier attempt", () => {
  it("is not counted before the new switch has stopped the stack", async () => {
    const stopped_at = new Date(T0 - 26 * 3600_000).toISOString();
    const m = migration({ state: "switching", stopped_at, downtime_ms: 26 * 3600_000, steps: [step("definition", "done", 5), step("stop", "running", 2), step("final_copy", "pending")] });
    const { w } = await show(m);
    expect(get(w, "migration-situation").text()).toBe("The stack is running on node-example-a.");
    w.unmount();
    const after = await show({ ...m, steps: [step("stop", "done", 90), step("final_copy", "running", 80)], stopped_at: new Date(T0 - 90_000).toISOString() });
    expect(get(after.w, "migration-situation").text()).toBe("The stack has been stopped for 90 seconds.");
    after.w.unmount();
  });
});

describe("F44, F45, F35: texts that said something else than what happens", () => {
  it("never says the stack keeps running in the dialog of a pre-copy that stops it", async () => {
    const checks = [row("copy_source", "database_none", "yellow")];
    const m = migration({ checks, choices: { accepted: ["copy_source.database_none"], macvlan_parents: {} }, max_downtime_minutes: 30 });
    for (const [locale, wrong, right] of [
      ["en", /keeps running/i, "stops it on node-example-a"],
      ["it", /resta acceso/i, "lo ferma su node-example-a"],
    ] as const) {
      const { w } = await show(m, {}, locale);
      await get(w, "migration-precopy").trigger("click");
      await flushPromises();
      const dialog = document.querySelector('[role="dialog"]')!.textContent!;
      expect(dialog).not.toMatch(wrong);
      expect(dialog).toContain(right);
      expect(dialog).toContain("30");
      w.unmount();
      document.body.innerHTML = "";
    }
    const plain = await show(migration());
    await get(plain.w, "migration-precopy").trigger("click");
    await flushPromises();
    expect(document.querySelector('[role="dialog"]')!.textContent).toContain("The stack keeps running on node-example-a.");
    plain.w.unmount();
  });

  it("says that a waiting backup may be skipped, and what to do with large items missing from the copy", async () => {
    const { w } = await show(
      migration({ checks: [row("stack_busy", "backup_waiting", "yellow"), row("copy_source", "items_not_in_copy", "yellow", { items: [{ name: "/srv/app-example/media", size: 5 * 2 ** 30 }] })] }),
    );
    expect(get(w, "check-stack_busy.backup_waiting").text()).toContain("may be skipped");
    const missing = get(w, "check-copy_source.items_not_in_copy").text();
    expect(missing).toMatch(/\/srv\/app-example\/media \(5\.4 GB\)/);
    expect(missing).toContain("raise the stack's maximum downtime");
    w.unmount();
  });
});

describe("F39: another interface for a macvlan network", () => {
  const chosen = (outcome: string, level: "green" | "yellow" | "red") =>
    migration({ checks: [row("macvlan", outcome, level, { items: [{ network: "lan-example", parent: "enp2s0" }] })], choices: { accepted: [], macvlan_parents: { "lan-example": "enp2s0" } } });

  for (const [outcome, level] of [["chosen", "green"], ["vlan_created", "green"], ["parent_shared_idle", "yellow"], ["parent_busy", "red"]] as const) {
    it(`can be chosen after the answer ${outcome}`, async () => {
      const m = chosen(outcome, level);
      const { w, calls } = await show(m, { [`PATCH /migrations/${MIG}`]: { body: { ...m, checks_pending: true } } });
      await get(w, "macvlan-change-lan-example").trigger("click");
      await flushPromises();
      expect(calls.find("PATCH", `/migrations/${MIG}`)[0]!.body).toEqual({ choices: { macvlan_parents: {} } });
      w.unmount();
    });
  }

  it("says what to do when the pre-copy already created the network on that interface", async () => {
    const prepared = { containers: [], volumes: [], networks: ["lan-example"], images: [], binds: [], portainer_stack: false };
    const { w } = await show({ ...chosen("chosen", "green"), state: "precopied", precopy: PRECOPY, prepared, can: IDLE });
    expect(has(w, "macvlan-change-lan-example")).toBe(false);
    expect(get(w, "macvlan-created-lan-example").text()).toContain("cancel the migration, remove what was prepared on node-example-b");
    w.unmount();
  });
});

describe("F41: what stays on the old node", () => {
  it("is listed once the migration is closed", async () => {
    const kept = [
      { kind: "bind", name: "/srv/app-example", reason: "bind" },
      { kind: "volume", name: "app-example_data", reason: "in_use_outside" },
    ];
    const { w } = await show(migration({ state: "closed", switched_at: "2026-12-15T10:00:00Z", left: { node_id: NODE_A, node_name: "node-example-a", containers: [], volumes: [], binds: ["/srv/app-example"], kept } }));
    const text = get(w, "migration-kept").text();
    expect(text).toContain("/srv/app-example (folder)");
    expect(text).toContain("A container outside the stack uses it.");
    w.unmount();
  });
});

describe("F47: alerts of a migration", () => {
  it("lead to the migration when the central names it", async () => {
    const alert = (event: string, params: object): AlertItem =>
      ({ id: OP, event, severity: "low", kind: "lasting", status: "open", params: { stack: "app-example", ...params }, stack_id: STACK, node_id: NODE_B, operation_id: null, created_at: "2026-12-16T09:00:00Z", last_seen_at: "2026-12-16T09:00:00Z", closed_at: null, closed_by: null, occurrences: 1, unread: false, delivery_failed: false }) as unknown as AlertItem;
    for (const [event, params] of [
      ["migration_waiting", {}],
      ["migration_rolled_back", {}],
      ["stack_not_restarted", { variant: "migration", reason: "rollback_blocked" }],
    ] as const) {
      const Host = defineComponent({ render: () => h(AlertCard, { alert: alert(event, { ...params, migration_id: MIG }), admin: true }) });
      const { wrapper: w } = await mountApp(Host, { path: "/" });
      expect(get(w, "alert-migration").attributes("href"), event).toBe(`/migrations/${MIG}`);
      w.unmount();
    }
  });
});
