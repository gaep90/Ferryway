// "Back to the old node" with its data, the way out when the new node is lost, and the codes the
// review fixes added (docs/dev/phase2-design.md, "Back to the old node, with its data"; review
// numbers F8, F29, F30). Pure functions where they are enough; the page for the dialogs.
import { flushPromises, type VueWrapper } from "@vue/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "@/api/client";
import en from "@/i18n/locales/en";
import it_ from "@/i18n/locales/it";
import { codeKey } from "@/lib/errors";
import { shownSteps, situationOf, stepNameKeys, type MigrationDetail } from "@/lib/migrations";
import { statusOf } from "@/lib/migrationStatus";
import { useAuthStore } from "@/stores/auth";
import MigrationView from "@/views/MigrationView.vue";
import { ADMIN, mockApi, mountApp } from "./helpers";
import { MIG, migration, NO_CAN, NODE_B, OP, row } from "./migration-fixtures";

const T0 = Date.parse("2026-12-16T10:00:00Z");
const SWITCHED = "2026-12-15T10:00:00Z";
const RETURN = ["recheck", "stop_new", "copy", "data", "switch_back", "start_old", "close", "rollback"];
/** The return's steps: done up to `current`, which has `state`, then pending; `patch` by name. */
const steps = (current: string, state: string, patch: Record<string, string> = {}) =>
  RETURN.map((name, i) => {
    const at = RETURN.indexOf(current);
    return { name, state: patch[name] ?? (i < at ? "done" : i === at ? state : "pending"), started_at: null, finished_at: null, message: null };
  });
const names = { from: "node-example-a", to: "node-example-b", stack: "app-example" };
const status = (patch: Partial<MigrationDetail>) => statusOf(migration({ switched_at: SWITCHED, ...patch }), names, { date: (s) => s, duration: String }, T0);
const keys = (lines: { key: string }[]) => lines.map((l) => l.key.split(".").pop());
const text = (catalog: unknown, key: string) => key.split(".").reduce<unknown>((o, p) => (o as Record<string, unknown> | undefined)?.[p], catalog);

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
async function show(patch: Partial<MigrationDetail>, action = "") {
  const detail = migration({ switched_at: SWITCHED, ...patch });
  const calls = mockApi({ [`GET /migrations/${MIG}`]: { body: detail }, [`POST /migrations/${MIG}/${action}`]: { status: 202, body: { operation_id: OP } } });
  const { wrapper: w } = await mountApp(MigrationView, { path: `/migrations/${MIG}` });
  useAuthStore().setUser(ADMIN);
  await flushPromises();
  const send = async (button: string, dialog: string) => {
    await get(w, button).trigger("click");
    await flushPromises();
    const said = get(w, dialog).element.closest('[role="dialog"]')!.textContent!;
    await get(w, `${dialog}-name`).setValue("app-example");
    await submit(w, `${dialog}-submit`);
    await get(w, "totp-input").setValue("123456");
    await submit(w, "stepup-submit");
    return { said, body: calls.find("POST", `/migrations/${MIG}/${action}`)[0]!.body };
  };
  return { w, send };
}

describe("F30, F8: the return brings the data back", () => {
  it("says so in the dialog, with the time it takes, and what happens without the data", async () => {
    const { w } = await show({ state: "pending_confirmation", max_downtime_minutes: 30, can: { ...NO_CAN, confirm: true, return: true } });
    await get(w, "migration-return").trigger("click");
    await flushPromises();
    expect((get(w, "return-copy-first").element as HTMLInputElement).checked).toBe(true);
    expect(get(w, "dialog-return").text()).toContain("Bring the data written on node-example-b back to node-example-a too");
    const on = get(w, "return-copy-text").text();
    expect(on).toContain("The stack stays stopped while");
    expect(on).toContain("30 minutes");
    expect(on).toContain("starts again on node-example-b");
    await get(w, "return-copy-first").setValue(false);
    expect(get(w, "return-copy-text").text()).toContain("stays only in the stopped stack on node-example-b");
    w.unmount();
  });

  it("does not let the data out after an attempt that wrote only part of them", async () => {
    const { w } = await show({ state: "pending_confirmation", failure_reason: "return_data_failed", failure_step: "data", origin_data: "partial", can: { ...NO_CAN, return: true } });
    expect(get(w, "migration-failure").text()).toContain("partly overwritten");
    await get(w, "migration-return").trigger("click");
    await flushPromises();
    const box = get(w, "return-copy-first").element as HTMLInputElement;
    expect([box.checked, box.disabled]).toEqual([true, true]);
    expect(get(w, "return-partial").text()).toContain("this box stays ticked");
    w.unmount();
  });

  it("knows that the stack is stopped from the stop on the new node to the start on the old one", () => {
    const at = (current: string, state = "running", patch = {}) => situationOf(migration({ state: "returning", switched_at: SWITCHED, steps: steps(current, state, patch) }));
    expect(at("recheck")).toBe("onNew");
    for (const name of ["copy", "data", "switch_back", "start_old"]) expect(at(name), name).toBe("down");
    expect(at("close")).toBe("onOld");
    // The way back: down until the stack is up again on the new node.
    const failed = { switch_back: "pending", start_old: "pending", close: "pending" };
    expect(at("data", "running", { ...failed, rollback: "running" })).toBe("down");
    expect(at("data", "failed", { ...failed, rollback: "done" })).toBe("onNew");
  });

  it("names the steps of the return for what they do there, and the failed one at once", () => {
    const back = steps("data", "running", { rollback: "running" });
    const m = { steps: back, state: "returning" as const, failure_step: "data" };
    expect(Object.fromEntries(shownSteps(m).map((s) => [s.name, s.state]))).toMatchObject({ data: "failed", rollback: "running" });
    for (const catalog of [en, it_]) {
      const name = (list: { name: string }[], step: string) => stepNameKeys(step, list).map((k) => text(catalog, k)).find((v) => typeof v === "string");
      const forth = [{ name: "stop" }, { name: "data" }];
      expect(name(back, "data")).not.toBe(name(forth, "data"));
      expect(name(back, "rollback")).not.toBe(name(forth, "rollback"));
      expect(name(back, "copy")).toBe(name(forth, "copy"));
    }
    expect(status({ state: "returning", steps: back, failure_reason: "return_data_failed", failure_step: "data" }).title.key).toMatch(/returnUndoing$/);
  });

  it("says at the end which data the old node has", () => {
    const returned = (patch: Partial<MigrationDetail>) => keys(status({ state: "returned", steps: steps("close", "done", { rollback: "skipped" }), ...patch }).lines);
    expect(returned({ origin_data: "returned" })).toEqual(["returnedData", "returnedKept"]);
    expect(returned({ origin_data: null })).toEqual(["returnedOldData", "returnedKept"]);
    const lost = { stop_new: "skipped", copy: "skipped", data: "skipped", rollback: "skipped" };
    expect(returned({ steps: steps("close", "done", lost) })).toEqual(["returnedOldData", "returnedLost"]);
    // After an attempt that had made a copy, that copy is what the old node starts with.
    expect(returned({ steps: steps("close", "done", { ...lost, data: "done" }), origin_data: "returned" })).toEqual(["returnedCopyData", "returnedLost"]);
  });
});

describe("F29: the new node is lost before the confirmation", () => {
  it("is what the page opens with, with the way out", async () => {
    const { w } = await show({ state: "pending_confirmation", can: { ...NO_CAN, return_lost: true } });
    expect(get(w, "migration-status").attributes("data-tone")).toBe("danger");
    expect(get(w, "migration-status-title").text()).toBe("Node node-example-b no longer answers");
    expect(has(w, "migration-return")).toBe(false);
    expect(get(w, "migration-next").text()).toContain("Restart on node-example-a without node-example-b");
    w.unmount();
  });

  it("says what the way out costs, and asks for it with the name and the code", async () => {
    const { w, send } = await show({ state: "pending_confirmation", can: { ...NO_CAN, return_lost: true } }, "return");
    const { said, body } = await send("migration-return-lost", "dialog-return-lost");
    expect(said).toContain("What was written on node-example-b since then is not on node-example-a");
    expect(said).toContain("as soon as it connects, Ferryway stops the stack there");
    expect(said).toContain("restore it");
    expect(body).toEqual({ name: "app-example", copy_first: false, arrival_lost: true });
    w.unmount();
  });

  it("has the same way out of a rollback that failed", async () => {
    const { w, send } = await show({ state: "rollback_failed", switched_at: null, failure_reason: "rollback_blocked", can: { ...NO_CAN, start_origin_lost: true } }, "start-origin");
    expect(has(w, "migration-start-origin")).toBe(false);
    expect(has(w, "migration-wait-arrival")).toBe(false);
    const { said, body } = await send("migration-start-origin-lost", "dialog-start-origin-lost");
    expect(said).toContain("as soon as it connects, Ferryway stops the stack there");
    expect(body).toEqual({ name: "app-example", arrival_lost: true });
    w.unmount();
  });

  it("offers the start on the new node when a return left the stack down there", async () => {
    const { w, send } = await show({ state: "pending_confirmation", arrival_healthy: false, failure_reason: "return_stop_unknown", failure_step: "stop_new", can: { ...NO_CAN, start_new: true, return: true } }, "start-new");
    expect(get(w, "migration-status").attributes("data-tone")).toBe("danger");
    expect(get(w, "migration-status-title").text()).toBe("On node-example-b the stack is not running as it should");
    // The reason is in the first panel: not a second time below.
    expect(get(w, "migration-reason").text()).toContain("without knowing how it ended");
    expect(has(w, "migration-failure")).toBe(false);
    const { body } = await send("migration-start-new", "dialog-start-new");
    expect(body).toEqual({ name: "app-example" });
    w.unmount();
  });
});

describe("F34: the page of an old stack that is down", () => {
  const down: Partial<MigrationDetail> = { state: "rolled_back", switched_at: null, failure_reason: "not_healthy", failure_step: "health", origin_healthy: false, downtime_ms: 292_000 };
  it("has the start button in the first panel, before the checks", async () => {
    const { w } = await show({ ...down, can: { ...NO_CAN, start_origin: true } });
    expect(get(w, "migration-status").find('[data-testid="migration-start-origin"]').exists()).toBe(true);
    w.unmount();
  });

  it("does not call the undo done, nor the stop over", () => {
    const rollback = [{ name: "rollback", state: "failed", started_at: null, finished_at: null, message: "not_healthy" }];
    const state = (origin_healthy: boolean) => shownSteps(migration({ ...down, origin_healthy, steps: rollback }))[0]!.state;
    expect(state(true)).toBe("done");
    expect(state(false)).toBe("failed");
    expect(keys(status(down).lines)).not.toContain("wasDown");
    expect(keys(status({ ...down, origin_healthy: true }).lines)).toContain("wasDown");
  });

  it("does not say that the old copy is untouched after a return that wrote part of the data", () => {
    const next = (origin_data: "partial" | null) => keys(status({ state: "pending_confirmation", origin_data }).next);
    expect(next(null)).toContain("confirmOrReturn");
    expect(next("partial")).toContain("confirmOrReturnAgain");
  });
});

describe("codes added by the review fixes", () => {
  const known = (key: string) => [en, it_].every((c) => typeof text(c, key) === "string");
  it("have a text in both languages", () => {
    const failures = ["items_changed", "old_stack_running", "origin_unreachable", "return_stop_failed", "return_stop_unknown", "return_copy_failed", "return_data_failed", "origin_start_failed", "arrival_not_healthy", "arrival_back", "origin_key_taken", "remove_failed"];
    expect(failures.filter((c) => !known(`migration.failures.${c}`))).toEqual([]);
    const refusals = ["origin_data_partial", "arrival_not_lost", "origin_key_taken", "old_stack_running", "items_changed"];
    expect(refusals.filter((c) => !known(codeKey(new ApiError(409, c), "migration") ?? ""))).toEqual([]);
    const kept = ["bind", "external_network", "image", "compose_folder", "in_use", "other_instance", "not_removed"];
    expect(kept.filter((c) => !known(`migration.keptReasons.${c}`))).toEqual([]);
    expect(["items.changed", "images.digest_unavailable"].filter((c) => !known(`migration.checks.${c}`))).toEqual([]);
    const alerts = ["return_stop_unknown", "arrival_not_healthy", "origin_waiting", "arrival_waiting", "recovery_hold", "central_restarted"];
    expect(alerts.filter((c) => !known(`alerts.migrationReasons.${c}`))).toEqual([]);
  });

  it("shows why a removal that was accepted did not succeed", async () => {
    const child = { id: OP, type: "stack.remove", state: "failed", node_id: NODE_B, step: null, progress: null, failure_reason: "portainer_ambiguous" };
    const prepared = { containers: ["app-example-web-1"], volumes: [], networks: [], images: [], binds: [], portainer_stack: true };
    const { w } = await show({ state: "returned", prepared, children: [child], can: { ...NO_CAN, remove_prepared: true } } as Partial<MigrationDetail>);
    expect(get(w, "migration-remove-failed").text()).toContain("Portainer has more than one stack with this name");
    w.unmount();
  });

  it("names what could not be measured", async () => {
    const { w } = await show({ switched_at: null, checks: [row("disk", "unknown", "yellow", { items: ["app-example_data"] })] });
    expect(get(w, "check-disk.unknown").text()).toContain("app-example_data");
    w.unmount();
  });
});
