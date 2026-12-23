import { flushPromises } from "@vue/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import { type Component, defineComponent, h } from "vue";
import enCatalog from "@/i18n/locales/en";
import itCatalog from "@/i18n/locales/it";
import { canCancel, canSwitchRoute, failureActions, needsStepUp, readiness, summaryLines, type RestoreDetail } from "@/lib/restores";
import { ApiError } from "@/api/client";
import { errorKey } from "@/lib/errors";
import { useAuthStore } from "@/stores/auth";
import StackRestores from "@/components/restore/StackRestores.vue";
import { typeKey } from "@/lib/activity";
import RestoreProgressView from "@/views/RestoreProgressView.vue";
import RestoresView from "@/views/RestoresView.vue";
import RestoreWizardView from "@/views/RestoreWizardView.vue";
import { ADMIN, mockApi, mountApp, OBSERVER } from "./helpers";

// Invented values only.
const STACK = "0190a0b2-0000-7000-8000-0000000000c1";
const NODE_A = "0190a0b2-0000-7000-8000-0000000000a1";
const COPY = "0190a0b2-0000-7000-8000-0000000000d1";
const PLAN = "0190a0b2-0000-7000-8000-0000000000f1";

function restore(patch: Partial<RestoreDetail> = {}): RestoreDetail {
  return {
    id: PLAN,
    state: "ready",
    run_state: null,
    mode: "in_place",
    stack_id: STACK,
    stack_name: "app-example",
    copy_id: COPY,
    copy_time: "2026-12-09T05:12:00Z",
    source_node_id: NODE_A,
    target_node_id: NODE_A,
    target_node_name: "node-example",
    operation_id: null,
    created_at: "2026-12-10T10:00:00Z",
    items: [
      { kind: "volume", source: "app_data", target: "app_data", selected: true, create: false },
      { kind: "bind", source: "/srv/app-example/cfg", target: "", selected: true, create: false },
    ],
    recreate_route: null,
    route_reason: null,
    skip_safety_copy: false,
    checks: [
      { id: "copy", level: "green", key: "restore.checks.copy_ok", params: {} },
      { id: "safety_copy", level: "green", key: "restore.checks.safety_copy_ok", params: {} },
    ],
    checks_pending: false,
    checked_at: new Date().toISOString(),
    step: null,
    phase: null,
    origin_action: null,
    data_written: false,
    safety_copy_id: null,
    switched_at: null,
    downtime_ms: null,
    failure_reason: null,
    result: {},
    steps: [],
    children: [],
    ...patch,
  };
}

const target = (mode: string, eligible: boolean, own = true) => ({
  node_id: NODE_A,
  name: "node-example",
  connected: eligible,
  active: true,
  eligible,
  reason: eligible ? null : mode === "full_stack" ? "same_node" : "node_not_connected",
  portainer: false,
  architecture: "amd64",
  agent_version: "0.1.0",
  is_stack_node: own,
});

async function mountAs(component: Component, user: typeof ADMIN | typeof OBSERVER, path: string, locale: "en" | "it" = "en") {
  const ctx = await mountApp(component, { path, locale });
  useAuthStore().setUser(user);
  await flushPromises();
  return ctx;
}

afterEach(() => {
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

describe("restore helpers", () => {
  it("asks for step-up in modes 1 and 3 only", () => {
    expect(needsStepUp("in_place")).toBe(true);
    expect(needsStepUp("full_stack")).toBe(true);
    expect(needsStepUp("new_volumes")).toBe(false);
  });

  it("blocks the start on red checks, unaccepted warnings and unticked targets", () => {
    const r = restore({
      mode: "full_stack",
      checks: [
        { id: "safety_copy", level: "red", key: "restore.checks.safety_copy_impossible", params: {} },
        { id: "targets", level: "yellow", key: "restore.checks.targets_not_empty", params: { targets: ["app_data"] } },
        { id: "recreate", level: "yellow", key: "restore.checks.files_differ", params: { files: ["/srv/a/compose.yaml"] } },
      ],
    });
    const none = { accepted: [], ticked: [], overwriteFiles: false, skipSafety: false };
    const blocked = readiness(r, none);
    expect(blocked.ok).toBe(false);
    expect(blocked.red.map((c) => c.id)).toEqual(["safety_copy"]);
    expect(blocked.unaccepted).toEqual(["targets", "recreate"]);
    expect(blocked.missingTicks).toEqual(["app_data"]);
    expect(blocked.filesUnticked).toBe(true);
    const all = { accepted: ["targets", "recreate"], ticked: ["app_data"], overwriteFiles: true, skipSafety: true };
    expect(readiness(r, all).ok).toBe(true);
  });

  it("writes the confirmation in order for each mode", () => {
    const ctx = { stack: "app-example", node: "node-b", origin: "node-a", date: "9 Dec", originReachable: true, safetyCopy: true };
    expect(summaryLines(restore(), ctx).map((l) => l.key)).toEqual([
      "restore.summary.safetyCopy",
      "restore.summary.stopInPlace",
      "restore.summary.overwrite",
      "restore.summary.startAgain",
    ]);
    expect(summaryLines(restore(), { ...ctx, safetyCopy: false })[0]?.key).toBe("restore.summary.stopInPlace");
    expect(summaryLines(restore({ mode: "new_volumes" }), ctx)[0]?.params.count).toBe(2);
    const full = summaryLines(restore({ mode: "full_stack" }), { ...ctx, originReachable: false }).map((l) => l.key);
    expect(full).toContain("restore.summary.originUnreachable");
  });

  it("offers the actions that match the failure", () => {
    expect(failureActions(restore({ state: "started", run_state: "failed", failure_reason: "data_failed", data_written: true, safety_copy_id: COPY }))).toEqual([
      "undo",
      "retry",
    ]);
    expect(failureActions(restore({ state: "started", run_state: "failed", failure_reason: "rollback_blocked", mode: "full_stack" }))).toEqual([
      "retry",
      "startAnyway",
    ]);
    expect(failureActions(restore({ state: "started", run_state: "succeeded" }))).toEqual([]);
    // The origin restart after a rollback was not healthy, or a stop closed by an administrator.
    expect(
      failureActions(restore({ state: "started", run_state: "failed", failure_reason: "recreate_failed", mode: "full_stack", result: { origin_not_healthy: true } })),
    ).toEqual(["retry", "startAnyway"]);
    expect(
      failureActions(restore({ state: "started", run_state: "failed", failure_reason: "origin_stop_failed", mode: "full_stack", result: { stop_unknown: COPY } })),
    ).toEqual(["retry", "startAnyway"]);
    // A restore of a restored catalog closed with no step on the nodes (recovery hold).
    expect(failureActions(restore({ state: "started", run_state: "failed", failure_reason: "recovery_hold" }))).toEqual([
      "retry",
      "startAnyway",
    ]);
    // A cancelled run whose restart was not healthy leaves the stack down too.
    expect(failureActions(restore({ state: "started", run_state: "cancelled", failure_reason: "cancelled", result: { healthy: false } }))).toEqual([
      "retry",
      "startAnyway",
    ]);
    expect(failureActions(restore({ state: "started", run_state: "cancelled", failure_reason: "cancelled" }))).toEqual(["retry"]);
    // After the switch the stack lives on the arrival node: nothing to start on the origin.
    expect(
      failureActions(restore({ state: "started", run_state: "failed", failure_reason: "not_healthy", mode: "full_stack", switched_at: "2026-12-09T05:12:00Z" })),
    ).toEqual(["retry"]);
  });
});

describe("restore wizard", () => {
  it("disables a mode with its reason, then runs an in-place restore with the double tick, typed name and step-up", async () => {
    const api = mockApi({
      [`GET /stacks/${STACK}`]: { body: { id: STACK, name: "app-example", node_id: NODE_A, node_name: "node-example", key: "compose:app-example", kind: "compose", status: "present" } },
      [`GET /stacks/${STACK}/copies`]: {
        body: [{ id: COPY, operation_id: null, repository_id: COPY, kind: "manual", data_snapshot_id: "a".repeat(64), meta_snapshot_id: "b".repeat(64), snapshot_time: "2026-12-09T05:12:00Z", size_bytes: 10, data_added_bytes: 1, file_count: 2, duration_s: 1, complete: true, unreadable_count: 0, downtime_ms: 1000, status: "ok", created_at: "2026-12-09T05:12:00Z" }],
      },
      "GET /restores/targets": (call) => ({
        body: [target(call.query.get("mode") ?? "", call.query.get("mode") !== "full_stack")],
      }),
      "POST /restores": { status: 201, body: { restore_id: PLAN } },
      [`GET /restores/${PLAN}`]: { body: restore() },
      [`POST /restores/${PLAN}/start`]: { status: 202, body: { operation_id: PLAN } },
    });
    const { wrapper, router } = await mountAs(RestoreWizardView, ADMIN, `/stacks/${STACK}/restore`);
    await wrapper.get('[data-testid="next-copy"]').trigger("click");
    expect(wrapper.get('[data-testid="mode-disabled-full_stack"]').text()).toContain("no other node");
    expect(wrapper.get('[data-testid="mode-full_stack"]').attributes("disabled")).toBeDefined();
    await wrapper.get('[data-testid="mode-in_place"]').setValue(true);
    await wrapper.get('[data-testid="next-mode"]').trigger("click");
    await flushPromises();
    expect(api.find("POST", "/restores")[0]?.body).toMatchObject({ stack_id: STACK, copy_id: COPY, mode: "in_place", target_node_id: null });
    expect(wrapper.find('[data-testid="check-copy"]').exists()).toBe(true);
    await wrapper.get('[data-testid="next-checks"]').trigger("click");
    expect(wrapper.get('[data-testid="summary"]').text()).toContain("safety copy");
    const start = () => wrapper.get('[data-testid="start"]');
    expect(start().attributes("disabled")).toBeDefined(); // typed name missing
    await wrapper.get('[data-testid="typed-name"]').setValue("app-example");
    expect(start().attributes("disabled")).toBeUndefined();
    await wrapper.get('[data-testid="safety-copy"]').setValue(false);
    expect(start().attributes("disabled")).toBeDefined(); // second tick required
    await wrapper.get('[data-testid="skip-understood"]').setValue(true);
    expect(start().attributes("disabled")).toBeUndefined();
    await start().trigger("click");
    await flushPromises();
    expect(api.find("POST", `/restores/${PLAN}/start`)).toHaveLength(0); // step-up first
    await wrapper.get('input[autocomplete="one-time-code"]').setValue("123456");
    await wrapper.get('[data-testid="stepup-submit"]').trigger("click");
    await flushPromises();
    const call = api.find("POST", `/restores/${PLAN}/start`)[0];
    expect(call?.headers["x-ferryway-totp"]).toBe("123456");
    expect(call?.body).toMatchObject({ name: "app-example", skip_safety_copy: true });
    expect(router.currentRoute.value.path).toBe(`/restores/${PLAN}`);
  });
});

describe("restore wizard, plan and checks", () => {
  const stack = { id: STACK, name: "app-example", node_id: NODE_A, node_name: "node-example", key: "compose:app-example", kind: "compose", status: "present" };
  const base = {
    [`GET /stacks/${STACK}`]: { body: stack },
    [`GET /stacks/${STACK}/copies`]: { body: [] },
    "GET /restores/targets": () => ({ body: [target("any", true)] }),
  };
  const open = async (handlers: Parameters<typeof mockApi>[0]) => {
    const api = mockApi({ ...base, ...handlers });
    const { wrapper } = await mountAs(RestoreWizardView, ADMIN, `/stacks/${STACK}/restore?plan=${PLAN}`);
    await flushPromises();
    return { api, wrapper };
  };
  const checkbox = (w: Awaited<ReturnType<typeof open>>["wrapper"], i: number) => w.get('[data-testid="step-checks"]').findAll('input[type="checkbox"]')[i]!;

  it("locks the items while the checks run: the central would refuse the change", async () => {
    const { wrapper } = await open({ [`GET /restores/${PLAN}`]: { body: restore({ state: "checking" }) } });
    expect(wrapper.find('[data-testid="checking"]').exists()).toBe(true);
    expect(checkbox(wrapper, 0).attributes("disabled")).toBeDefined();
    wrapper.unmount();
  });

  it("shows why a change failed, puts the plan back and clears the message after the next one", async () => {
    let refused = true;
    const { wrapper } = await open({
      [`GET /restores/${PLAN}`]: () => ({ body: restore() }),
      [`PATCH /restores/${PLAN}`]: () => (refused ? { status: 409, body: { code: "not_draft" } } : { body: restore() }),
    });
    await checkbox(wrapper, 0).setValue(false);
    await flushPromises();
    expect(wrapper.find('[data-testid="wizard-error"]').exists()).toBe(true);
    expect((checkbox(wrapper, 0).element as HTMLInputElement).checked).toBe(true);
    refused = false;
    await checkbox(wrapper, 0).setValue(false);
    await flushPromises();
    expect(wrapper.find('[data-testid="wizard-error"]').exists()).toBe(false);
  });

  it("keeps 'create it' available after it was unticked", async () => {
    const item = { kind: "volume" as const, source: "app_data", target: "app_data", selected: true, create: true };
    let create = true;
    const answer = () => ({ body: restore({ items: [{ ...item, create }] }) });
    const { wrapper } = await open({
      [`GET /restores/${PLAN}`]: answer,
      [`PATCH /restores/${PLAN}`]: () => ((create = false), answer()),
    });
    await checkbox(wrapper, 1).setValue(false);
    await flushPromises();
    expect((checkbox(wrapper, 1).element as HTMLInputElement).checked).toBe(false);
  });

  it("reports a failed 'check again' and asks to accept warnings again after new checks", async () => {
    let fail = true;
    const warned = restore({ mode: "full_stack", checks: [{ id: "recreate", level: "yellow", key: "restore.checks.portainer_unreachable", params: {} }] });
    const { wrapper } = await open({
      [`GET /restores/${PLAN}`]: () => ({ body: warned }),
      [`POST /restores/${PLAN}/check`]: () => (fail ? { status: 500, body: {} } : { body: warned }),
    });
    const accept = () => wrapper.get('[data-testid="check-recreate"]').get('input[type="checkbox"]');
    await accept().setValue(true);
    await wrapper.get('[data-testid="check-again"]').trigger("click");
    await flushPromises();
    expect(wrapper.find('[data-testid="wizard-error"]').exists()).toBe(true);
    fail = false;
    await wrapper.get('[data-testid="check-again"]').trigger("click");
    await flushPromises();
    expect(wrapper.find('[data-testid="wizard-error"]').exists()).toBe(false);
    expect((accept().element as HTMLInputElement).checked).toBe(false);
  });

  it("says that the checks are too old while the page stays open, on the last step too", async () => {
    vi.useFakeTimers({ now: new Date("2026-12-10T10:00:00Z") });
    try {
      const { wrapper } = await open({ [`GET /restores/${PLAN}`]: () => ({ body: restore({ checked_at: "2026-12-10T10:00:00Z" }) }) });
      await wrapper.get('[data-testid="next-checks"]').trigger("click");
      expect(wrapper.find('[data-testid="checks-stale"]').exists()).toBe(false);
      await vi.advanceTimersByTimeAsync(31 * 60_000);
      expect(wrapper.find('[data-testid="checks-stale"]').exists()).toBe(true);
      wrapper.unmount();
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("restore wizard, definition-only copy", () => {
  it("marks the copy and offers the whole-stack restore only", async () => {
    mockApi({
      [`GET /stacks/${STACK}`]: { body: { id: STACK, name: "app-example", node_id: NODE_A, node_name: "node-example", key: "compose:app-example", kind: "compose", status: "present" } },
      [`GET /stacks/${STACK}/copies`]: {
        body: [{ id: COPY, operation_id: null, repository_id: COPY, kind: "scheduled", data_snapshot_id: "a".repeat(64), meta_snapshot_id: "b".repeat(64), snapshot_time: "2026-12-09T05:12:00Z", size_bytes: 0, data_added_bytes: 0, file_count: 0, duration_s: 1, complete: true, unreadable_count: 0, downtime_ms: null, status: "ok", created_at: "2026-12-09T05:12:00Z", definition_only: true }],
      },
      "GET /restores/targets": () => ({ body: [target("any", true)] }),
    });
    const { wrapper } = await mountAs(RestoreWizardView, ADMIN, `/stacks/${STACK}/restore`, "it");
    expect(wrapper.get(`[data-testid="copy-definition-only-${COPY}"]`).text()).toBe("Solo definizione");
    await wrapper.get('[data-testid="next-copy"]').trigger("click");
    for (const m of ["in_place", "new_volumes"]) {
      expect(wrapper.get(`[data-testid="mode-${m}"]`).attributes("disabled")).toBeDefined();
      expect(wrapper.get(`[data-testid="mode-disabled-${m}"]`).text()).toContain("solo la definizione");
    }
    expect(wrapper.get('[data-testid="mode-full_stack"]').attributes("disabled")).toBeUndefined();
  });

  it("has a text for the central's refusal of a partial restore from such a copy", () => {
    expect(errorKey(new ApiError(422, "definition_only_copy"))).toBe("errors.definitionOnlyCopy");
  });
});

describe("restore wizard, copies kept on another destination", () => {
  const copy = (id: string, destination_id: string, destination_name: string) => ({
    id, operation_id: null, repository_id: id, kind: "scheduled", data_snapshot_id: "a".repeat(64), meta_snapshot_id: "b".repeat(64),
    snapshot_time: "2026-12-09T05:12:00Z", size_bytes: 10, data_added_bytes: 1, file_count: 2, duration_s: 1, complete: true,
    unreadable_count: 0, downtime_ms: null, status: "ok", created_at: "2026-12-09T05:12:00Z", destination_id, destination_name,
  });
  const OLD = "0190a0b2-0000-7000-8000-0000000000d7";
  const NEW = "0190a0b2-0000-7000-8000-0000000000d8";
  const COPY2 = "0190a0b2-0000-7000-8000-0000000000d2";

  it("names the destination of each copy once they sit on more than one", async () => {
    const stack = { id: STACK, name: "app-example", node_id: NODE_A, node_name: "node-example", key: "compose:app-example", kind: "compose", status: "present" };
    mockApi({
      [`GET /stacks/${STACK}`]: { body: stack },
      [`GET /stacks/${STACK}/copies`]: { body: [copy(COPY, NEW, "nas-new"), copy(COPY2, OLD, "nas-old")] },
      "GET /restores/targets": () => ({ body: [target("any", true)] }),
    });
    const { wrapper } = await mountAs(RestoreWizardView, ADMIN, `/stacks/${STACK}/restore`);
    expect(wrapper.get(`[data-testid="copy-destination-${COPY}"]`).text()).toBe("nas-new");
    expect(wrapper.get(`[data-testid="copy-destination-${COPY2}"]`).text()).toBe("nas-old");
    wrapper.unmount();

    mockApi({
      [`GET /stacks/${STACK}`]: { body: stack },
      [`GET /stacks/${STACK}/copies`]: { body: [copy(COPY, NEW, "nas-new"), copy(COPY2, NEW, "nas-new")] },
      "GET /restores/targets": () => ({ body: [target("any", true)] }),
    });
    const one = await mountAs(RestoreWizardView, ADMIN, `/stacks/${STACK}/restore`);
    expect(one.wrapper.find(`[data-testid="copy-destination-${COPY}"]`).exists()).toBe(false);
  });
});

describe("restore progress", () => {
  it("shows the failure, the safety copy undo and retry; observers get no buttons", async () => {
    const failed = restore({ state: "started", run_state: "failed", failure_reason: "data_failed", data_written: true, safety_copy_id: COPY,
      steps: [{ name: "data", state: "failed", started_at: null, finished_at: null, message: null }],
      children: [{ id: COPY, type: "restore.data", state: "failed", node_id: NODE_A, failure_reason: "restic", progress: null }] });
    mockApi({ [`GET /restores/${PLAN}`]: { body: failed } });
    const { wrapper } = await mountAs(RestoreProgressView, ADMIN, `/restores/${PLAN}`);
    await flushPromises();
    expect(wrapper.get('[data-testid="failure"]').text()).toContain("partly restored");
    expect(wrapper.find('[data-testid="action-undo"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="action-retry"]').exists()).toBe(true);
    expect(wrapper.get('[data-testid="restore-children"]').text()).toContain("Write the data");
    wrapper.unmount();
    const obs = await mountAs(RestoreProgressView, OBSERVER, `/restores/${PLAN}`);
    await flushPromises();
    expect(obs.wrapper.find('[data-testid="action-undo"]').exists()).toBe(false);
  });

  it("asks for the typed name before starting a blocked stack anyway", async () => {
    const blocked = restore({ state: "started", run_state: "failed", failure_reason: "rollback_blocked", mode: "full_stack" });
    mockApi({ [`GET /restores/${PLAN}`]: { body: blocked } });
    const { wrapper } = await mountAs(RestoreProgressView, ADMIN, `/restores/${PLAN}`, "it");
    await flushPromises();
    expect(wrapper.get('[data-testid="failure"]').text()).toContain("entrambi i nodi");
    expect(wrapper.get('[data-testid="action-start-anyway"]').attributes("disabled")).toBeDefined();
  });

  it("explains a Portainer outcome that stayed unknown, and an unknown Portainer code", async () => {
    const blocked = restore({ state: "started", run_state: "failed", failure_reason: "rollback_blocked", mode: "full_stack",
      result: { portainer_error: "deploy_unknown" } });
    mockApi({ [`GET /restores/${PLAN}`]: { body: blocked } });
    const { wrapper } = await mountAs(RestoreProgressView, ADMIN, `/restores/${PLAN}`);
    await flushPromises();
    expect(wrapper.get('[data-testid="portainer-error"]').text()).toContain("never runs on two nodes");
    wrapper.unmount();
    mockApi({ [`GET /restores/${PLAN}`]: { body: { ...blocked, result: { portainer_error: "http_500" } } } });
    const other = await mountAs(RestoreProgressView, ADMIN, `/restores/${PLAN}`);
    await flushPromises();
    expect(other.wrapper.get('[data-testid="portainer-error"]').text()).toContain("(http_500)");
  });
});

describe("restore progress, after the end and on failures of the page itself", () => {
  const CLAIM = "0190a0b2-0000-7000-8000-0000000000e1";
  const CHILD = "0190a0b2-0000-7000-8000-0000000000e2";
  const claim = { id: CLAIM, node_id: NODE_A, node_name: "node-example", key: "compose:app-example", kind: "remnant", restore_id: PLAN, origin_unreachable: false, detail: null, stopped_at: null, created_at: "2026-12-10T10:00:00Z" };
  const moved = restore({ state: "started", run_state: "succeeded", mode: "full_stack", switched_at: "2026-12-10T10:00:00Z" });

  it("lets an administrator forget what was left on the original node", async () => {
    const api = mockApi({
      [`GET /restores/${PLAN}`]: { body: moved },
      [`GET /stacks/${STACK}/claims`]: { body: { claims: [claim], history: [] } },
      [`POST /stacks/${STACK}/claims/${CLAIM}/forget`]: { body: { state: "forgotten" } },
    });
    const { wrapper } = await mountAs(RestoreProgressView, ADMIN, `/restores/${PLAN}`);
    await flushPromises();
    const button = wrapper.get('[data-testid="forget-remnant"]');
    expect(button.attributes("disabled")).toBeDefined();
    await wrapper.get('[data-testid="remnants"] input').setValue("app-example");
    expect(button.attributes("disabled")).toBeUndefined();
    await button.trigger("click");
    await flushPromises();
    expect(api.find("POST", `/stacks/${STACK}/claims/${CLAIM}/forget`)[0]?.body).toEqual({ name: "app-example" });
  });

  it("clears a loading error once the page loads again, and asks again for what is still missing", async () => {
    vi.useFakeTimers();
    try {
      let answers = 0;
      const api = mockApi({
        [`GET /restores/${PLAN}`]: { body: moved },
        [`GET /stacks/${STACK}/claims`]: () => (++answers === 1 ? { status: 500, body: {} } : { body: { claims: [claim], history: [] } }),
      });
      const { wrapper } = await mountAs(RestoreProgressView, ADMIN, `/restores/${PLAN}`);
      await flushPromises();
      expect(wrapper.find('[data-testid="load-error"]').exists()).toBe(true);
      expect(wrapper.find('[data-testid="remnants"]').exists()).toBe(false);
      await vi.advanceTimersByTimeAsync(2100);
      await flushPromises();
      expect(wrapper.find('[data-testid="load-error"]').exists()).toBe(false);
      expect(wrapper.find('[data-testid="remnants"]').exists()).toBe(true);
      const calls = api.find("GET", `/stacks/${STACK}/claims`);
      expect(calls[1]?.headers["x-ferryway-background"]).toBe("1");
      await vi.advanceTimersByTimeAsync(4100);
      expect(api.find("GET", `/stacks/${STACK}/claims`)).toHaveLength(2);
      wrapper.unmount();
    } finally {
      vi.useRealTimers();
    }
  });

  it("closes a node operation with an unknown outcome, with typed name and code; observers cannot", async () => {
    const stuck = restore({ state: "started", run_state: "running", step: "data",
      children: [{ id: CHILD, type: "restore.data", state: "unknown", node_id: NODE_A, failure_reason: null, progress: null },
        { id: COPY, type: "backup", state: "unknown", node_id: NODE_A, failure_reason: null, progress: null }] });
    const api = mockApi({
      [`GET /restores/${PLAN}`]: { body: stuck },
      [`POST /restores/${PLAN}/children/${CHILD}/close`]: { body: { state: "failed" } },
    });
    const { wrapper } = await mountAs(RestoreProgressView, ADMIN, `/restores/${PLAN}`);
    await flushPromises();
    // The safety copy is a backup: it is closed from its own Activity page.
    expect(wrapper.findAll('[data-testid="close-child"]')).toHaveLength(1);
    await wrapper.get('[data-testid="close-child"]').trigger("click");
    await flushPromises();
    await wrapper.get('[data-testid="typed-name"]').setValue("app-example");
    wrapper.get('[data-testid="typed-submit"]').element.closest("form")!.dispatchEvent(new Event("submit"));
    await flushPromises();
    await wrapper.get('[data-testid="totp-input"]').setValue("123456");
    wrapper.get('[data-testid="stepup-submit"]').element.closest("form")!.dispatchEvent(new Event("submit"));
    await flushPromises();
    const call = api.find("POST", `/restores/${PLAN}/children/${CHILD}/close`)[0];
    expect(call?.body).toEqual({ name: "app-example" });
    expect(call?.headers["x-ferryway-totp"]).toBe("123456");
    wrapper.unmount();
    const obs = await mountAs(RestoreProgressView, OBSERVER, `/restores/${PLAN}`);
    await flushPromises();
    expect(obs.wrapper.find('[data-testid="close-child"]').exists()).toBe(false);
  });
});

describe("restore progress, another restore in the same page", () => {
  it("loads the restore of the new address after a finished one", async () => {
    const other = "0190a0b2-0000-7000-8000-0000000000f2";
    const done = (id: string, name: string) => restore({ id, stack_name: name, state: "started", run_state: "succeeded" });
    mockApi({
      [`GET /restores/${PLAN}`]: { body: done(PLAN, "app-example") },
      [`GET /restores/${other}`]: { body: done(other, "db-example") },
    });
    const { wrapper, router } = await mountAs(RestoreProgressView, ADMIN, `/restores/${PLAN}`);
    await flushPromises();
    expect(wrapper.text()).toContain("app-example");
    await router.push(`/restores/${other}`);
    await flushPromises();
    expect(wrapper.text()).toContain("db-example");
    wrapper.unmount();
  });
});

describe("restore cancel and route", () => {
  const live = { state: "started" as const, run_state: "running", mode: "full_stack" as const };

  it("offers cancel only while the central accepts it", () => {
    expect(canCancel(restore({ ...live, step: "data" }))).toBe(true);
    expect(canCancel(restore({ ...live, step: "recreate", result: { portainer_create_sent: true } }))).toBe(false);
    expect(canCancel(restore({ ...live, step: "recreate", phase: "waiting_portainer", result: { portainer_create_sent: true } }))).toBe(true);
    expect(canCancel(restore({ ...live, step: "start" }))).toBe(false);
    expect(canCancel(restore({ ...live, step: "close", switched_at: new Date().toISOString() }))).toBe(false);
    expect(canCancel(restore({ state: "started", run_state: "failed" }))).toBe(false);
  });

  it("offers the agent route only when Portainer cannot have the stack", () => {
    expect(canSwitchRoute(restore({ ...live, phase: "waiting_portainer" }))).toBe(true);
    expect(canSwitchRoute(restore({ ...live, phase: "waiting_portainer", result: { portainer_create_sent: true } }))).toBe(false);
    expect(canSwitchRoute(restore({ ...live, phase: null }))).toBe(false);
  });

  it("hides cancel and the agent route while Portainer deploys the stack", async () => {
    const deploying = restore({ ...live, step: "recreate", result: { portainer_create_sent: true } });
    mockApi({ [`GET /restores/${PLAN}`]: { body: deploying } });
    const { wrapper } = await mountAs(RestoreProgressView, ADMIN, `/restores/${PLAN}`);
    await flushPromises();
    expect(wrapper.find('[data-testid="action-cancel"]').exists()).toBe(false);
    wrapper.unmount();
    mockApi({ [`GET /restores/${PLAN}`]: { body: { ...deploying, phase: "waiting_portainer" } } });
    const waiting = await mountAs(RestoreProgressView, ADMIN, `/restores/${PLAN}`);
    await flushPromises();
    expect(waiting.wrapper.find('[data-testid="action-cancel"]').exists()).toBe(true);
    expect(waiting.wrapper.find('[data-testid="switch-route"]').exists()).toBe(false);
  });

  it("explains a refused cancel or route instead of a generic conflict", () => {
    expect(errorKey(new ApiError(409, "not_cancellable"), "restore")).toBe("errors.restoreNotCancellable");
    expect(errorKey(new ApiError(409, "portainer_create_sent"), "restore")).toBe("errors.restorePortainerCreateSent");
    // The same code from the Activity page keeps its own meaning there.
    expect(errorKey(new ApiError(409, "not_cancellable"))).toBe("errors.conflict");
    for (const cat of [enCatalog, itCatalog]) {
      expect(cat.errors.restoreNotCancellable).toBeTruthy();
      // The central refuses a cancel for in-place restores too: the text names no Portainer.
      expect(cat.errors.restoreNotCancellable).not.toContain("Portainer");
      expect(cat.errors.restorePortainerCreateSent).toBeTruthy();
      expect(cat.restore.startAnywayRefused.portainer_deploying).toContain("Portainer");
    }
  });

  it("explains every route fallback reason of the central", () => {
    for (const reason of ["portainer_not_expressible", "portainer_refused", "single_container", "portainer_additional_files", "compose_files_incomplete"]) {
      expect(Object.keys(enCatalog.restore.routeReasons)).toContain(reason);
    }
  });
});

describe("restores list", () => {
  it("says that the stack is missing, not its node, and 'no restore yet' only once the list was read", async () => {
    const answers = {
      "GET /restores": { body: [] },
      "GET /stacks": { body: [{ id: STACK, name: "app-example", node_id: NODE_A, node_name: "node-example", key: "compose:app-example", kind: "compose", status: "missing" }] },
    };
    mockApi(answers);
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval"] });
    const { wrapper } = await mountAs(RestoresView, ADMIN, "/restores");
    await vi.advanceTimersByTimeAsync(10_000); // the helper signs the user in after the first load
    vi.useRealTimers();
    expect(wrapper.get('[data-testid="restore-stacks"]').text()).toContain("Missing");
    expect(wrapper.find('[data-testid="restores-empty"]').exists()).toBe(true);
    wrapper.unmount();
    mockApi({ "GET /restores": { status: 500, body: {} } });
    const failed = await mountAs(RestoresView, ADMIN, "/restores");
    await flushPromises();
    expect(failed.wrapper.find('[data-testid="restores-empty"]').exists()).toBe(false);
    failed.wrapper.unmount();
  });

  it("explains a close refused because the operation has settled", () => {
    expect(errorKey(new ApiError(409, "not_unknown"), "deleteStack")).toBe("backup.errors.not_unknown");
  });
});

describe("restore catalogs", () => {
  it("has every check key and failure in both languages", () => {
    const checks = Object.keys(enCatalog.restore.checks);
    expect(Object.keys(itCatalog.restore.checks)).toEqual(checks);
    for (const key of ["copy_gone", "targets_not_empty", "unsafe_settings", "origin_unreachable", "names_exist", "images_unavailable"]) {
      expect(checks).toContain(key);
    }
    expect(Object.keys(itCatalog.restore.failures)).toEqual(Object.keys(enCatalog.restore.failures));
    expect(Object.keys(itCatalog.restore.routeReasons)).toEqual(Object.keys(enCatalog.restore.routeReasons));
    expect(Object.keys(itCatalog.restore.portainerErrors)).toEqual(Object.keys(enCatalog.restore.portainerErrors));
  });
});

describe("restore on the stack page", () => {
  const OTHER = "0190a0b2-0000-7000-8000-0000000000f2";
  const block = (admin: boolean) => defineComponent({ render: () => h(StackRestores, { stackId: STACK, admin }) });
  const summary = (id: string, state: string, run: string | null) => ({
    id,
    state,
    run_state: run,
    mode: "full_stack",
    stack_id: STACK,
    stack_name: "app-example",
    copy_time: "2026-12-09T05:12:00Z",
    target_node_name: "node-example-b",
    failure_reason: null,
    created_at: "2026-12-10T10:00:00Z",
  });

  it("shows the restore in progress, what was left on the other node and the wizard button", async () => {
    mockApi({
      "GET /restores": { body: [summary(PLAN, "started", "running"), summary(OTHER, "started", "succeeded")] },
      [`GET /stacks/${STACK}/claims`]: {
        body: {
          claims: [
            { id: "c1", node_id: NODE_A, node_name: "node-example", key: "compose:app-example", kind: "remnant", restore_id: OTHER,
              origin_unreachable: false, detail: null, stopped_at: null, created_at: "2026-12-10T10:00:00Z" },
            { id: "c2", node_id: NODE_A, node_name: "node-example", key: "compose:other", kind: "reserved", restore_id: PLAN,
              origin_unreachable: false, detail: null, stopped_at: null, created_at: "2026-12-10T10:00:00Z" },
          ],
          history: [],
        },
      },
    });
    const { wrapper } = await mountAs(block(true), ADMIN, `/stacks/${STACK}`);
    await flushPromises();
    expect(wrapper.get('[data-testid="stack-restore-current"] a').attributes("href")).toBe(`/restores/${PLAN}`);
    const remnants = wrapper.get('[data-testid="stack-restore-remnants"]');
    expect(remnants.findAll("li")).toHaveLength(1);
    expect(remnants.get("a").attributes("href")).toBe(`/restores/${OTHER}`);
    // One restore at a time: the button waits for the current one.
    expect(wrapper.get('[data-testid="stack-restore-start"]').attributes("disabled")).toBeDefined();
    wrapper.unmount();
  });

  it("opens the wizard for administrators only", async () => {
    mockApi({
      "GET /restores": { body: [summary(OTHER, "started", "failed")] },
      [`GET /stacks/${STACK}/claims`]: { body: { claims: [], history: [] } },
    });
    const { wrapper, router } = await mountAs(block(true), ADMIN, `/stacks/${STACK}`);
    await flushPromises();
    expect(wrapper.find('[data-testid="stack-restore-current"]').exists()).toBe(false);
    await wrapper.get('[data-testid="stack-restore-start"]').trigger("click");
    await flushPromises();
    expect(router.currentRoute.value.path).toBe(`/stacks/${STACK}/restore`);
    wrapper.unmount();
    const obs = await mountAs(block(false), OBSERVER, `/stacks/${STACK}`);
    await flushPromises();
    expect(obs.wrapper.find('[data-testid="stack-restore-start"]').exists()).toBe(false);
    expect(obs.wrapper.find(`[data-testid="stack-restore-${OTHER}"]`).exists()).toBe(true);
  });

  it("names every restore operation type in both languages", () => {
    const types = ["restore", "restore.volume.create", "restore.network.create", "restore.data", "restore.data.check",
      "restore.images.check", "restore.stack.recreate", "restore.stack.check", "stack.stop", "stack.start"];
    for (const catalog of [enCatalog, itCatalog]) {
      for (const type of types) {
        const key = typeKey(type);
        expect(key, type).not.toBeNull();
        const value = key!.split(".").reduce<unknown>((node, part) => (node as Record<string, unknown>)?.[part], catalog);
        expect(typeof value, `${type} ${key}`).toBe("string");
      }
    }
  });
});
