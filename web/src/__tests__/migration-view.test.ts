// Phase 2 pages against a mocked migration API: arrival node, the migration page in its states,
// the stack page entry, the Overview card and the Activity links.
import { flushPromises, type VueWrapper } from "@vue/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { type Component, defineComponent, h } from "vue";
import type { Overview } from "@/api/overview";
import type { ActivityOperation } from "@/api/types";
import { useAuthStore } from "@/stores/auth";
import ActivityView from "@/views/ActivityView.vue";
import OperationView from "@/views/OperationView.vue";
import MigrationsView from "@/views/MigrationsView.vue";
import MigrationTargetView from "@/views/MigrationTargetView.vue";
import MigrationView from "@/views/MigrationView.vue";
import OverviewView from "@/views/OverviewView.vue";
import StackDetailView from "@/views/StackDetailView.vue";
import StackRestores from "@/components/restore/StackRestores.vue";
import en from "@/i18n/locales/en";
import it_ from "@/i18n/locales/it";
import { MIGRATION_STATES, phaseOf } from "@/lib/migrations";
import { ADMIN, mockApi, mountApp, OBSERVER, type Reply } from "./helpers";
import { CHILD, MIG, MIG_2, migration, NO_CAN, NODE_A, NODE_B, OP, row, STACK, TARGETS } from "./migration-fixtures";
import { COMPOSE_DETAIL } from "./stack-fixtures";

const T0 = Date.parse("2026-12-16T10:00:00Z");

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval", "Date"], now: T0 });
});
afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

async function mountAs(component: Component, user: typeof ADMIN | typeof OBSERVER, path: string, locale: "en" | "it" = "en") {
  const ctx = await mountApp(component, { path, locale });
  useAuthStore().setUser(user);
  await flushPromises();
  return ctx;
}

const get = (w: VueWrapper, id: string) => w.get(`[data-testid="${id}"]`);
const has = (w: VueWrapper, id: string) => w.find(`[data-testid="${id}"]`).exists();

async function submit(w: VueWrapper, id: string) {
  get(w, id).element.closest("form")!.dispatchEvent(new Event("submit"));
  await flushPromises();
}
async function stepUp(w: VueWrapper, code = "123456") {
  await get(w, "totp-input").setValue(code);
  await submit(w, "stepup-submit");
}

describe("arrival node page", () => {
  it("lists the nodes, a disabled one with its reason, creates the migration and opens it", async () => {
    const api = mockApi({
      [`GET /stacks/${STACK}`]: { body: { ...COMPOSE_DETAIL, migration: null } },
      "GET /migrations/targets": { body: TARGETS },
      "POST /migrations": { status: 201, body: { migration_id: MIG } },
      [`GET /migrations/${MIG}`]: { body: migration({ state: "checking", checks: [], checks_pending: true }) },
    });
    const { wrapper: w, router } = await mountAs(MigrationTargetView, ADMIN, `/stacks/${STACK}/migrate`);
    expect(api.find("GET", "/migrations/targets")[0]!.query.get("stack_id")).toBe(STACK);
    expect(get(w, "target-node-example-c").attributes("disabled")).toBeDefined();
    expect(get(w, "target-reason-node-example-c").text()).toBe("Its agent is too old for migrations: update it.");
    expect(get(w, "target-card-node-example-b").text()).toContain("Portainer: env-example-b");
    expect(get(w, "migration-target-submit").attributes("disabled")).toBeDefined();
    await get(w, "target-node-example-b").setValue(true);
    await get(w, "migration-target-submit").trigger("click");
    await flushPromises();
    expect(api.find("POST", "/migrations")[0]!.body).toEqual({ stack_id: STACK, target_node_id: NODE_B, images_from: "old_node" });
    expect(router.currentRoute.value.fullPath).toBe(`/migrations/${MIG}`);
    w.unmount();
  });

  it("downloads the images again only when asked to", async () => {
    const api = mockApi({
      [`GET /stacks/${STACK}`]: { body: { ...COMPOSE_DETAIL, migration: null } },
      "GET /migrations/targets": { body: TARGETS },
      "POST /migrations": { status: 201, body: { migration_id: MIG } },
      [`GET /migrations/${MIG}`]: { body: migration({ state: "checking", checks: [], checks_pending: true }) },
    });
    const { wrapper: w } = await mountAs(MigrationTargetView, ADMIN, `/stacks/${STACK}/migrate`);
    expect((get(w, "images-from-old_node").element as HTMLInputElement).checked).toBe(true);
    await get(w, "target-node-example-b").setValue(true);
    await get(w, "images-from-registry").setValue(true);
    await get(w, "migration-target-submit").trigger("click");
    await flushPromises();
    expect(api.find("POST", "/migrations")[0]!.body).toMatchObject({ images_from: "registry" });
    w.unmount();
  });

  it("says when no node can receive the stack, and links an open migration instead of the cards", async () => {
    mockApi({
      [`GET /stacks/${STACK}`]: { body: { ...COMPOSE_DETAIL, migration: null } },
      "GET /migrations/targets": { body: { ...TARGETS, targets: [TARGETS.targets[1]] } },
    });
    let { wrapper: w } = await mountAs(MigrationTargetView, ADMIN, `/stacks/${STACK}/migrate`, "it");
    expect(get(w, "migration-target-none").text()).toContain("Per ora nessun altro nodo può ricevere questo stack.");
    w.unmount();
    // With no other node at all there is no reason to read next to a node.
    mockApi({
      [`GET /stacks/${STACK}`]: { body: COMPOSE_DETAIL },
      "GET /migrations/targets": { body: { ...TARGETS, targets: [] } },
    });
    ({ wrapper: w } = await mountAs(MigrationTargetView, ADMIN, `/stacks/${STACK}/migrate`));
    expect(get(w, "migration-target-none").text()).toContain("There are no other nodes: to migrate this stack, add one.");
    w.unmount();
    mockApi({
      [`GET /stacks/${STACK}`]: { body: { ...COMPOSE_DETAIL, migration: { id: MIG, state: "precopied" } } },
      "GET /migrations/targets": { body: { migratable: { ok: false, reason: "migration_open" }, targets: [] } },
    });
    ({ wrapper: w } = await mountAs(MigrationTargetView, ADMIN, `/stacks/${STACK}/migrate`));
    expect(get(w, "migration-target-open").find("a").attributes("href")).toBe(`/migrations/${MIG}`);
    expect(has(w, "migration-targets")).toBe(false);
    w.unmount();
  });
});

describe("migration page", () => {
  function api(detail: ReturnType<typeof migration>, extra: Record<string, Reply | Reply[] | ((c: never) => Reply)> = {}) {
    return mockApi({ [`GET /migrations/${MIG}`]: { body: detail }, ...(extra as object) });
  }

  it("shows the checks red first with their texts, saves an accept tick and a macvlan choice without preselection", async () => {
    const m = migration({
      checks: [
        row("ports", "free", "green", { items: [{ port: 8080, protocol: "tcp" }] }),
        row("images", "copy", "yellow", { items: [{ reference: "registry.example.test/app:1", size: 2048, services: ["web"] }] }),
        row("macvlan", "parent_missing", "red", { items: [{ network: "lan-example", parent: "eth1", candidates: ["enp2s0"] }] }),
      ],
    });
    const calls = api(m, {
      [`PATCH /migrations/${MIG}`]: (c: { body: { choices: Record<string, unknown> } }) => ({
        body: { ...m, choices: { ...m.choices, ...c.body.choices } },
      }),
    } as never);
    const { wrapper: w } = await mountAs(MigrationView, ADMIN, `/migrations/${MIG}`);
    const levels = w.findAll('[data-testid="migration-checks"] > li').map((li) => li.attributes("data-level"));
    expect(levels).toEqual(["red", "yellow"]);
    // The checks that are fine are folded, and still in the page.
    expect(get(w, "migration-checks-ok").text()).toContain("Checks that are fine: 1");
    expect(get(w, "check-macvlan.parent_missing").text()).toContain("Blocking:");
    expect(get(w, "check-ports.free").text()).toContain("The published ports are free on node-example-b.");
    expect(get(w, "local-images").text()).toContain("registry.example.test/app:1");
    expect(get(w, "check-images.copy").text()).toContain("Copy these images to node-example-b");
    // Step 2 of 5, the pre-copy blocked with the reasons as text.
    expect(get(w, "migration-step-checks").attributes("aria-current")).toBe("step");
    expect(get(w, "migration-precopy").attributes("disabled")).toBeDefined();
    expect(get(w, "migration-precopy").attributes("aria-describedby")).toBe("migration-next");
    expect(w.get("#migration-next").text()).toContain("Choose the network interface to use on node-example-b.");
    expect(w.get("#migration-next").text()).toContain("Read the warnings and accept them one by one.");

    const select = get(w, "macvlan-select-lan-example");
    expect((select.element as HTMLSelectElement).value).toBe("");
    await get(w, "accept-images.copy").setValue(true);
    await flushPromises();
    expect(calls.find("PATCH", `/migrations/${MIG}`)[0]!.body).toEqual({ choices: { accepted: ["images.copy"] } });
    await select.setValue("enp2s0");
    await flushPromises();
    expect(calls.find("PATCH", `/migrations/${MIG}`)[1]!.body).toEqual({ choices: { macvlan_parents: { "lan-example": "enp2s0" } } });
    w.unmount();
  });

  it("starts the pre-copy with a plain confirmation when nothing blocks", async () => {
    const m = migration({ checks: [row("copy_source", "database_none", "yellow")], choices: { accepted: ["copy_source.database_none"], macvlan_parents: {} } });
    const calls = api(m, { [`POST /migrations/${MIG}/precopy`]: { status: 202, body: { operation_id: OP } } });
    const { wrapper: w } = await mountAs(MigrationView, ADMIN, `/migrations/${MIG}`);
    expect(has(w, "migration-blocked")).toBe(false);
    expect(has(w, "migration-next")).toBe(false);
    await get(w, "migration-precopy").trigger("click");
    await flushPromises();
        expect(has(w, "dialog-precopy-name")).toBe(false);
    await submit(w, "dialog-precopy-submit");
    expect(calls.find("POST", `/migrations/${MIG}/precopy`)).toHaveLength(1);
    expect(calls.find("POST", `/migrations/${MIG}/precopy`)[0]!.headers["x-ferryway-totp"]).toBeUndefined();
    w.unmount();
  });

  it("shows the pre-copy progress per operation with a progress bar and an Activity link", async () => {
    const m = migration({
      state: "precopying",
      can: { ...NO_CAN, cancel: true },
      children: [{ id: CHILD, type: "restore.data", state: "running", node_id: NODE_B, step: "data", progress: { percent: 42, bytes_done: 42, total_bytes: 100 }, failure_reason: null }],
    });
    api(m);
    const { wrapper: w } = await mountAs(MigrationView, ADMIN, `/migrations/${MIG}`);
    expect(get(w, "migration-status").text()).toContain("The stack is running on node-example-a.");
    const bar = w.get('[role="progressbar"]');
    expect(bar.attributes("aria-valuenow")).toBe("42");
    expect(get(w, `migration-child-${CHILD}`).find("a").attributes("href")).toBe(`/activity/${CHILD}`);
    expect(get(w, "migration-cancel").text()).toBe("Cancel the migration");
    w.unmount();
  });

  it("switches with the typed name and the step-up, and shows the new checks when the central refuses", async () => {
    const m = migration({
      state: "precopied",
      precopy: { copy_id: null, copy_time: "2026-12-16T08:00:00Z", hot: true, finished_at: "2026-12-16T09:00:00Z", duration_ms: 1000 },
      max_downtime_minutes: 30,
      can: { ...NO_CAN, switch: true, precopy: true, cancel: true, check: true, edit_choices: true },
    });
    // After the refusal the central's detail carries the new red row.
    const red = { ...m, checks: [...m.checks, row("ports", "taken", "red", { items: [{ port: 8080, protocol: "tcp" }] })] };
    const calls = mockApi({
      [`GET /migrations/${MIG}`]: [{ body: m }, { body: red }],
      [`POST /migrations/${MIG}/switch`]: { status: 409, body: { detail: "checks_failed", code: "checks_failed" } },
    });
    const { wrapper: w } = await mountAs(MigrationView, ADMIN, `/migrations/${MIG}`);
    expect(get(w, "migration-step-switch").attributes("aria-current")).toBe("step");
    const summary = get(w, "migration-summary").text();
    expect(summary).toContain("Its restart policy becomes “no”");
    expect(summary).toContain("If the final copy is not done within 30 minutes from the stop, Ferryway goes back to node-example-a by itself.");
    expect(get(w, "migration-precopy").text()).toBe("Pre-copy again");
    await get(w, "migration-switch-start").trigger("click");
    await flushPromises();
    await get(w, "dialog-switch-name").setValue("app-other");
    await submit(w, "dialog-switch-submit");
    expect(get(w, "dialog-switch").text()).toContain("The name does not match “app-example”.");
    await get(w, "dialog-switch-name").setValue("app-example");
    await submit(w, "dialog-switch-submit");
    expect(get(w, "stepup-summary").text()).toBe("Stop app-example on node-example-a and start it on node-example-b");
    await stepUp(w);
    const sent = calls.find("POST", `/migrations/${MIG}/switch`)[0]!;
    expect(sent.body).toEqual({ name: "app-example" });
    expect(sent.headers["x-ferryway-totp"]).toBe("123456");
    expect(get(w, "migration-changed").text()).toContain("something changed on the nodes since the checks");
    expect(get(w, "check-ports.taken").attributes("data-level")).toBe("red");
    expect(get(w, "migration-switch-start").attributes("disabled")).toBeDefined();
    w.unmount();
  });

  it("counts the stop during the switch and offers Portainer again while waiting for it", async () => {
    const m = migration({
      state: "switching",
      stopped_at: new Date(T0 - 90_000).toISOString(),
      steps: [
        { name: "stop", state: "done", started_at: "2026-12-16T09:58:30Z", finished_at: "2026-12-16T09:58:40Z", message: null },
        { name: "recreate", state: "running", started_at: "2026-12-16T09:59:00Z", finished_at: null, message: null },
      ],
      can: { ...NO_CAN, cancel: true, portainer_retry: true },
    });
    const calls = api(m, { [`POST /migrations/${MIG}/portainer-retry`]: { status: 202, body: {} } });
    const { wrapper: w } = await mountAs(MigrationView, ADMIN, `/migrations/${MIG}`);
    expect(get(w, "migration-situation").text()).toBe("The stack has been stopped for 90 seconds.");
    // A rollback that never started is no step of a switch that works.
    expect(has(w, "stretch-step-rollback")).toBe(false);
    expect(get(w, "stretch-step-recreate").text()).toContain("Create the stack on the new node");
    // Cancel is offered because the central says so (P12).
    expect(has(w, "migration-cancel")).toBe(true);
    await get(w, "migration-portainer-retry").trigger("click");
    await flushPromises();
    expect(calls.find("POST", `/migrations/${MIG}/portainer-retry`)).toHaveLength(1);
    w.unmount();
  });

  it("after a failed rollback keeps the start on the old node disabled while the new node does not answer", async () => {
    api(migration({ state: "rollback_failed", failure_step: "health", failure_reason: "rollback_blocked", can: { ...NO_CAN } }));
    let { wrapper: w } = await mountAs(MigrationView, ADMIN, `/migrations/${MIG}`);
    expect(get(w, "migration-status").text()).toContain("Ferryway cannot tell whether it runs on node-example-b.");
    expect(get(w, "migration-next").text()).toContain("Press “Stop it again on node-example-b”");
    expect(get(w, "migration-start-origin").attributes("disabled")).toBeDefined();
    expect(get(w, "migration-start-origin").attributes("aria-describedby")).toBe("start-origin-reason");
    expect(get(w, "migration-wait-arrival").text()).toContain("so that the stack never runs on two nodes");
    w.unmount();

    const calls = api(migration({ state: "rollback_failed", can: { ...NO_CAN, start_origin: true } }), {
      [`POST /migrations/${MIG}/start-origin`]: { status: 409, body: { detail: "arrival_unreachable", code: "arrival_unreachable" } },
    });
    ({ wrapper: w } = await mountAs(MigrationView, ADMIN, `/migrations/${MIG}`));
    await get(w, "migration-start-origin").trigger("click");
    await flushPromises();
    await get(w, "dialog-start-origin-name").setValue("app-example");
    await submit(w, "dialog-start-origin-submit");
    expect(get(w, "stepup-summary").text()).toBe("Start app-example on node-example-a");
    await stepUp(w);
    expect(calls.find("POST", `/migrations/${MIG}/start-origin`)).toHaveLength(1);
    expect(get(w, "migration-start-refused").text()).toContain("The new node does not answer");
    w.unmount();
  });

  it("after a failed rollback offers to stop the stack again on the new node", async () => {
    const calls = api(migration({ state: "rollback_failed", failure_reason: "portainer_deploy_unknown", can: { ...NO_CAN, arrival_stop: true } }), {
      [`POST /migrations/${MIG}/arrival-stop`]: { status: 202, body: { operation_id: "op-example" } },
    });
    const { wrapper: w } = await mountAs(MigrationView, ADMIN, `/migrations/${MIG}`);
    expect(get(w, "migration-reason").text()).toContain("Portainer was still deploying the stack on node-example-b");
    expect(get(w, "migration-next").text()).toContain("Look at the stack in the Portainer of node-example-b");
    expect(get(w, "migration-arrival-stop").text()).toBe("Stop it again on node-example-b");
    await get(w, "migration-arrival-stop").trigger("click");
    await flushPromises();
    expect(calls.find("POST", `/migrations/${MIG}/arrival-stop`)).toHaveLength(1);
    w.unmount();
  });

  it("waits for the confirmation: result, reverse-proxy reminder, old stack, and the three actions with step-up", async () => {
    const m = migration({
      state: "pending_confirmation",
      switched_at: "2026-12-08T10:00:00Z",
      waiting_days: 8,
      downtime_ms: 45_000,
      left: {
        node_id: NODE_A,
        node_name: "node-example-a",
        containers: ["app-example-web-1"],
        volumes: [{ name: "app-example_data", size: 4096 }],
        binds: ["/srv/app-example/cfg"],
        kept: [{ kind: "network", name: "proxy-example", reason: "external" }],
      },
      can: { ...NO_CAN, confirm: true, return: true },
    });
    const calls = api(m, {
      [`POST /migrations/${MIG}/confirm`]: { status: 202, body: {} },
      [`POST /migrations/${MIG}/return`]: { status: 202, body: { operation_id: OP } },
    });
    const { wrapper: w } = await mountAs(MigrationView, ADMIN, `/migrations/${MIG}`);
    expect(get(w, "migration-step-confirm").attributes("aria-current")).toBe("step");
    expect(get(w, "migration-status-title").text()).toBe("app-example now runs on node-example-b");
    expect(get(w, "proxy-line-reminder").text()).toBe("If a reverse proxy or a DNS record points at 192.0.2.10, point it at 192.0.2.20.");
    expect(get(w, "proxy-new").text()).toContain("same ports");
    expect(get(w, "migration-left").text()).toContain("app-example_data");
    expect(get(w, "migration-kept").text()).toContain("proxy-example (network)");
    expect(get(w, "migration-waiting-long").text()).toContain("waiting for 8 days");

    await get(w, "migration-return").trigger("click");
    await flushPromises();
    expect((get(w, "return-copy-first").element as HTMLInputElement).checked).toBe(true);
    expect(get(w, "return-copy-text").text()).toContain("starts again on node-example-b");
    await get(w, "return-copy-first").setValue(false);
    await get(w, "dialog-return-name").setValue("app-example");
    await submit(w, "dialog-return-submit");
    expect(get(w, "stepup-summary").text()).toBe("Stop app-example on node-example-b and start it again on node-example-a");
    await stepUp(w);
    expect(calls.find("POST", `/migrations/${MIG}/return`)[0]!.body).toEqual({ name: "app-example", copy_first: false });

    await get(w, "migration-confirm").trigger("click");
    await flushPromises();
    expect(get(w, "dialog-confirm").text()).toContain("app-example-web-1");
    await get(w, "dialog-confirm-name").setValue("app-example");
    await submit(w, "dialog-confirm-submit");
    expect(get(w, "stepup-summary").text()).toBe("Delete the old copy of app-example on node-example-a");
    await stepUp(w, "654321");
    const confirm = calls.find("POST", `/migrations/${MIG}/confirm`)[0]!;
    expect(confirm.body).toEqual({ name: "app-example" });
    expect(confirm.headers["x-ferryway-totp"]).toBe("654321");
    w.unmount();
  });

  it("after a return removes what was left with the typed name and the step-up; before, with the typed name only", async () => {
    const prepared = { containers: [], volumes: ["app-example_data"], networks: ["app-example_default"], images: [], binds: [], portainer_stack: false };
    let calls = api(migration({ state: "returned", switched_at: "2026-12-08T10:00:00Z", prepared, can: { ...NO_CAN, remove_prepared: true } }), {
      [`POST /migrations/${MIG}/remove-prepared`]: { status: 202, body: {} },
    });
    let { wrapper: w } = await mountAs(MigrationView, ADMIN, `/migrations/${MIG}`);
    expect(get(w, "migration-prepared").text()).toContain("Left on node-example-b");
    await get(w, "migration-remove-prepared").trigger("click");
    await flushPromises();
    await get(w, "dialog-remove-prepared-name").setValue("app-example");
    await submit(w, "dialog-remove-prepared-submit");
    await stepUp(w);
    expect(calls.find("POST", `/migrations/${MIG}/remove-prepared`)[0]!.headers["x-ferryway-totp"]).toBe("123456");
    w.unmount();

    calls = api(migration({ state: "cancelled", failure_reason: "cancelled", prepared, can: { ...NO_CAN, remove_prepared: true, retry: true } }), {
      [`POST /migrations/${MIG}/remove-prepared`]: { status: 202, body: {} },
      [`POST /migrations/${MIG}/retry`]: { status: 201, body: { migration_id: MIG_2 } },
      [`GET /migrations/${MIG_2}`]: { body: migration({ id: MIG_2 }) },
    });
    let router;
    ({ wrapper: w, router } = await mountAs(MigrationView, ADMIN, `/migrations/${MIG}`));
    expect(get(w, "migration-steps").text()).toContain("stopped here");
    expect(get(w, "migration-prepared").text()).toContain("Prepared on node-example-b");
    await get(w, "migration-remove-prepared").trigger("click");
    await flushPromises();
    await get(w, "dialog-remove-prepared-name").setValue("app-example");
    await submit(w, "dialog-remove-prepared-submit");
    expect(has(w, "totp-input")).toBe(false);
    expect(calls.find("POST", `/migrations/${MIG}/remove-prepared`)[0]!.body).toEqual({ name: "app-example" });
    await get(w, "migration-retry").trigger("click");
    await flushPromises();
    expect(router.currentRoute.value.fullPath).toBe(`/migrations/${MIG_2}`);
    w.unmount();
  });

  it("shows an observer the state and no action, in Italian", async () => {
    api(migration({ state: "pending_confirmation", switched_at: "2026-12-15T10:00:00Z", can: { ...NO_CAN, confirm: true, return: true } }));
    const { wrapper: w } = await mountAs(MigrationView, OBSERVER, `/migrations/${MIG}`, "it");
    expect(get(w, "migration-state").text()).toBe("In attesa della tua conferma");
    expect(get(w, "migration-title").text()).toBe("Migrazione: app-example");
    expect(has(w, "migration-actions")).toBe(false);
    expect(w.text()).toContain("Solo gli amministratori avviano o confermano le migrazioni.");
    w.unmount();
  });

  it("closes an operation whose outcome is unknown with the typed name and the step-up", async () => {
    const m = migration({
      state: "switching",
      children: [{ id: CHILD, type: "migration.copy", state: "unknown", node_id: NODE_A, step: "final_copy", progress: null, failure_reason: null }],
      can: { ...NO_CAN },
    });
    const calls = api(m, { [`POST /migrations/${MIG}/children/${CHILD}/close`]: { body: m } });
    const { wrapper: w } = await mountAs(MigrationView, ADMIN, `/migrations/${MIG}`);
    expect(get(w, `migration-child-${CHILD}`).text()).toContain("Copy the data");
    await get(w, `migration-child-close-${CHILD}`).trigger("click");
    await flushPromises();
    await get(w, "dialog-close-child-name").setValue("app-example");
    await submit(w, "dialog-close-child-submit");
    await stepUp(w);
    expect(calls.find("POST", `/migrations/${MIG}/children/${CHILD}/close`)[0]!.body).toEqual({ name: "app-example" });
    w.unmount();
  });
});

describe("migration page: what stops it and what to do", () => {
  const show = async (detail: ReturnType<typeof migration>, extra: object = {}) => {
    const calls = mockApi({ [`GET /migrations/${MIG}`]: { body: detail }, ...extra });
    const { wrapper: w } = await mountAs(MigrationView, ADMIN, `/migrations/${MIG}`);
    return { w, calls };
  };
  const child = (type: string, state: string, node_id: string, failure_reason: string | null = null) => ({ id: CHILD, type, state, node_id, step: null, progress: null, failure_reason });

  it("names a queued operation, which the central sends as pending, and why one failed", async () => {
    const { w } = await show(migration({ state: "checking", checks: [], checks_pending: true, children: [child("migration.check", "pending", NODE_B)] }));
    expect(get(w, `migration-child-${CHILD}`).text()).toContain("Waiting");
    expect(get(w, `migration-child-${CHILD}`).text()).toContain("on node-example-b");
    w.unmount();
    const failed = await show(migration({ state: "failed", failure_reason: "image_failed", failure_step: "images", children: [child("image.export", "failed", NODE_A, "stream")] }));
    expect(get(failed.w, `migration-child-${CHILD}`).text()).toContain("The transfer of an image was cut off.");
    expect(get(failed.w, "migration-reason").text()).toBe("An image could not be copied to node-example-b.");
    failed.w.unmount();
  });

  it("does not say the stack runs when it came back unhealthy, after an undo or after a return", async () => {
    const undone = await show(migration({ state: "rolled_back", failure_reason: "not_healthy", failure_step: "health", children: [child("stack.start", "failed", NODE_A, "not_healthy")] }));
    expect(get(undone.w, "migration-status").attributes("data-tone")).toBe("danger");
    expect(get(undone.w, "migration-status-title").text()).toContain("on node-example-a the stack did not start well");
    expect(has(undone.w, "migration-situation")).toBe(false);
    undone.w.unmount();
    const returned = await show(migration({ state: "returned", switched_at: "2026-12-15T10:00:00Z", failure_reason: "origin_not_healthy", failure_step: "start_old" }));
    expect(get(returned.w, "migration-status-title").text()).toContain("did not start well");
    expect(get(returned.w, "migration-next").text()).toContain("containers on node-example-a now");
    returned.w.unmount();
  });

  it("says why a return was refused, about the right node, and keeps the stack where it is", async () => {
    const { w } = await show(
      migration({ state: "pending_confirmation", switched_at: "2026-12-15T10:00:00Z", failure_reason: "final_copy_failed", failure_step: "copy", can: { ...NO_CAN, confirm: true, return: true } }),
    );
    expect(get(w, "migration-failure").text()).toContain("The copy of the data on node-example-b did not succeed, or took longer than the stack's maximum downtime: the stack stays on node-example-b.");
    w.unmount();
  });

  it("shows a stopped clean-up as stopped, not as running", async () => {
    const { w } = await show(migration({ state: "cleaning", switched_at: "2026-12-15T10:00:00Z", failure_reason: "remnant_running", can: { ...NO_CAN, retry_cleanup: true } }));
    expect(get(w, "migration-status").attributes("data-tone")).toBe("warning");
    expect(get(w, "migration-status").find(".animate-spin").exists()).toBe(false);
    expect(get(w, "migration-next").text()).toContain("Try the clean-up again");
    w.unmount();
  });

  it("says which checks could not run on which node, and never leaves a wrong macvlan choice without a way out", async () => {
    const m = migration({
      checks: [
        row("nodes", "unreachable", "red", { items: ["arrival"], failure: "host_view" }),
        row("macvlan", "parent_busy", "red", { items: [{ network: "lan-example", parent: "enp2s0" }] }),
      ],
      choices: { accepted: [], macvlan_parents: { "lan-example": "enp2s0" } },
    });
    const { w, calls } = await show(m, { [`PATCH /migrations/${MIG}`]: { body: { ...m, state: "checking", checks_pending: true } } });
    expect(get(w, "check-nodes.unreachable").text()).toContain("The check on node node-example-b could not run. The agent could not read ports");
    expect(get(w, "check-macvlan.parent_busy").text()).toContain("lan-example on enp2s0");
    await get(w, "macvlan-change-lan-example").trigger("click");
    await flushPromises();
    expect(calls.find("PATCH", `/migrations/${MIG}`)[0]!.body).toEqual({ choices: { macvlan_parents: {} } });
    w.unmount();
  });

  it("lists what the clean-up left on the old node with the agent's reason", async () => {
    const kept = [
      { kind: "container", name: "app-example-extra-1", reason: "not_held" },
      { kind: "volume", name: "app-example_data", reason: "remove_failed" },
      { kind: "network", name: "app-example_default", reason: "a_new_reason" },
    ];
    const { w } = await show(migration({ state: "closed", switched_at: "2026-12-15T10:00:00Z", left: { node_id: NODE_A, node_name: "node-example-a", containers: [], volumes: [], binds: [], kept } }));
    const text = get(w, "migration-kept").text();
    expect(text).toContain("app-example-extra-1 (container)");
    expect(text).toContain("it was added later");
    expect(text).toContain("Docker refused to remove it.");
    expect(text).not.toContain("a_new_reason");
    w.unmount();
  });

  it("offers to remove what was prepared only while something can be removed, and another node after the end", async () => {
    const images = { containers: [], volumes: [], networks: [], images: ["registry.example.test/app:1"], binds: ["/srv/app-example"], portainer_stack: false };
    const { w } = await show(migration({ state: "cancelled", failure_reason: "expired", prepared: images, can: { ...NO_CAN, remove_prepared: true, retry: true } }));
    expect(has(w, "migration-remove-prepared")).toBe(false);
    expect(get(w, "migration-prepared").text()).toContain("registry.example.test/app:1");
    expect(get(w, "migration-other-node").attributes("href")).toBe(`/stacks/${STACK}/migrate`);
    expect(get(w, "migration-reason").text()).toContain("cancelled by itself");
    w.unmount();
  });
});

describe("migration page in every state", () => {
  const WIZARD = ["target", "checks", "precopy", "switch", "confirm"];
  for (const locale of ["en", "it"] as const) {
    for (const state of MIGRATION_STATES) {
      it(`renders ${state} (${locale}) with its badge, its step and no warning`, async () => {
        const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
        const error = vi.spyOn(console, "error").mockImplementation(() => undefined);
        const switched = ["pending_confirmation", "returning", "cleaning", "closed", "returned"].includes(state);
        const m = migration({
          state,
          switched_at: switched ? "2026-12-15T10:00:00Z" : null,
          failure_reason: ["failed", "rolled_back", "rolling_back", "rollback_failed", "cleaning"].includes(state) ? "not_healthy" : null,
          failure_step: state === "rolling_back" ? "health" : null,
          checks_pending: state === "checking" || state === "switch_checking",
          can: { ...NO_CAN, cancel: !switched && state !== "cancelled" && state !== "failed" },
        });
        mockApi({ [`GET /migrations/${MIG}`]: { body: m } });
        const { wrapper: w } = await mountAs(MigrationView, ADMIN, `/migrations/${MIG}`, locale);
        const catalog = locale === "en" ? en : it_;
        expect(get(w, "migration-state").text()).toBe(catalog.migration.states[state]);
        const { step } = phaseOf(m);
        // Once closed no step is the current one: all are done.
        expect(get(w, `migration-step-${WIZARD[step - 1]}`).attributes("aria-current")).toBe(state === "closed" ? undefined : "step");
        expect(w.text()).not.toMatch(/\{[a-z_]+\}/i);
        expect(warn).not.toHaveBeenCalled();
        expect(error).not.toHaveBeenCalled();
        w.unmount();
        warn.mockRestore();
        error.mockRestore();
      });
    }
  }
});

describe("migration entries elsewhere", () => {
  it("lists open and past migrations and, for administrators, the stacks with their way in", async () => {
    mockApi({
      "GET /migrations": {
        body: {
          items: [
            { ...migration({ state: "pending_confirmation", waiting_days: 9 }) },
            { ...migration({ id: MIG_2, state: "closed" }) },
          ],
          next_cursor: null,
        },
      },
      "GET /stacks": { body: [{ ...COMPOSE_DETAIL, id: STACK }, { ...COMPOSE_DETAIL, id: "0190a0b2-0000-7000-8000-0000000000c9", name: "lost-example", status: "missing" }] },
    });
    const { wrapper: w } = await mountAs(MigrationsView, ADMIN, "/migrations");
    expect(get(w, `migration-row-${MIG}`).text()).toContain("Waiting for your confirmation");
    expect(get(w, `migration-days-${MIG}`).text()).toBe("9 days");
    expect(get(w, "migrations-past").text()).toContain("Completed");
    const stacks = get(w, "migration-stacks").text();
    expect(stacks).toContain("Node lost: use a full restore");
    // The stack with an open migration shows its state instead of "Migrate".
    expect(has(w, `migrate-${STACK}`)).toBe(false);
    w.unmount();
  });

  it("puts the migrate button in the stack header, disabled with its reason, and the banner above the tabs", async () => {
    mockApi({
      [`GET /stacks/${COMPOSE_DETAIL.id}`]: { body: { ...COMPOSE_DETAIL, migration: { id: MIG, state: "pending_confirmation" } } },
      [`GET /migrations/${MIG}`]: { body: migration({ state: "pending_confirmation", switched_at: "2026-12-15T10:00:00Z", waiting_days: 1 }) },
    });
    let { wrapper: w } = await mountAs(StackDetailView, ADMIN, `/stacks/${COMPOSE_DETAIL.id}`);
    expect(get(w, "stack-migrate").attributes("disabled")).toBeDefined();
    expect(get(w, "stack-migrate").attributes("aria-describedby")).toBe("migrate-reason");
    expect(get(w, "stack-migrate-reason").text()).toBe("A migration of this stack is already open.");
    expect(get(w, "migration-banner").text()).toContain("Its old copy is still on node node-example-a, stopped, until you confirm.");
    expect(get(w, "migration-banner-link").attributes("href")).toBe(`/migrations/${MIG}`);
    w.unmount();

    const calls = mockApi({
      [`GET /stacks/${COMPOSE_DETAIL.id}`]: { body: { ...COMPOSE_DETAIL, migration: null } },
      "GET /migrations/targets": { body: { migratable: { ok: false, reason: "portainer_down" }, targets: [] } },
    });
    ({ wrapper: w } = await mountAs(StackDetailView, ADMIN, `/stacks/${COMPOSE_DETAIL.id}`));
    expect(calls.find("GET", "/migrations/targets")).toHaveLength(1);
    expect(get(w, "stack-migrate-reason").text()).toContain("The Portainer of this stack does not answer");
    expect(has(w, "migration-banner")).toBe(false);
    w.unmount();

    // Observers see the banner, not the button; a failing targets call leaves the button enabled.
    mockApi({ [`GET /stacks/${COMPOSE_DETAIL.id}`]: { body: { ...COMPOSE_DETAIL, migration: null } } });
    ({ wrapper: w } = await mountAs(StackDetailView, OBSERVER, `/stacks/${COMPOSE_DETAIL.id}`));
    expect(has(w, "stack-migrate")).toBe(false);
    w.unmount();
  });

  it("keeps a migration's claim out of the stack's restore block", async () => {
    mockApi({
      "GET /restores": { body: [] },
      [`GET /stacks/${STACK}/claims`]: {
        body: {
          claims: [
            { id: "c1", node_id: NODE_A, node_name: "node-example-a", key: "compose:app-example", kind: "remnant", restore_id: null, migration_id: MIG, origin_unreachable: false, detail: null, stopped_at: null, created_at: "2026-12-15T10:00:00Z" },
          ],
          history: [],
        },
      },
    });
    const Host = defineComponent({ render: () => h(StackRestores, { stackId: STACK, admin: false }) });
    const { wrapper: w } = await mountApp(Host, { path: "/" });
    await flushPromises();
    expect(has(w, "stack-restores-empty")).toBe(true);
    expect(has(w, "stack-restore-remnants")).toBe(false);
    w.unmount();
  });

  it("shows the Overview card only with an open migration, with the 7-day badge and links", async () => {
    const base: Overview = {
      generated_at: "2026-12-16T10:00:00Z",
      last_round: null,
      next_rounds: [],
      stacks_total: 1,
      stacks: [],
      stacks_without_recent_copy: [],
      stacks_unscheduled: [],
      nodes_total: 2,
      nodes_unreachable: [],
      destinations: [],
      alerts: { open: 0, open_by_severity: {} },
      maintenance: { to_verify: 0, not_checked_14d: 0, prune_failed: 0, unknown_copies: 0 },
      migrations: { pending: [], running: [], attention: [] },
    };
    mockApi({ "GET /overview": { body: base } });
    let { wrapper: w } = await mountAs(OverviewView, OBSERVER, "/");
    expect(has(w, "overview-migrations")).toBe(false);
    w.unmount();
    const one = { id: MIG, stack_id: STACK, stack_name: "app-example", from_node_name: "node-example-a", to_node_name: "node-example-b", since: "2026-12-08T10:00:00Z" };
    mockApi({
      "GET /overview": {
        body: {
          ...base,
          migrations: {
            pending: [{ ...one, state: "pending_confirmation", waiting_days: 8, percent: null }],
            running: [{ ...one, id: MIG_2, state: "precopying", waiting_days: null, percent: 42 }],
            attention: [],
          },
        },
      },
    });
    ({ wrapper: w } = await mountAs(OverviewView, OBSERVER, "/"));
    const card = get(w, "overview-migrations");
    expect(card.text()).toContain("Waiting for your confirmation");
    expect(card.text()).toContain("Pre-copy running 42%");
    expect(get(w, `overview-migration-days-${MIG}`).text()).toBe("8 days");
    expect(get(w, `overview-migration-${MIG}`).attributes("href")).toBe(`/migrations/${MIG}`);
    expect(card.find('a[href="/migrations"]').exists()).toBe(true);
    w.unmount();
  });

  it("links a migration's operations to the migration in Activity", async () => {
    const op: ActivityOperation = {
      id: OP,
      type: "migration.switch",
      status: "running",
      state: "running",
      detail: null,
      failure_reason: null,
      warnings: null,
      node_id: null,
      node_name: null,
      stack_id: STACK,
      stack_name: "app-example",
      requested_by: ADMIN.id,
      requested_by_name: ADMIN.username,
      copy_kind: null,
      retry_of: null,
      created_at: "2026-12-16T09:58:00Z",
      sent_at: null,
      started_at: "2026-12-16T09:58:06Z",
      finished_at: null,
      unknown_since: null,
      cancel_requested: false,
      duration_s: null,
      downtime_ms: null,
      migration_id: MIG,
    };
    mockApi({ "GET /operations": { body: { items: [op], next_cursor: null } } });
    const { wrapper: w } = await mountAs(ActivityView, OBSERVER, "/activity", "it");
    expect(get(w, `activity-row-${OP}`).text()).toContain("Migrazione: passaggio");
    expect(get(w, `activity-migration-${OP}`).attributes("href")).toBe(`/migrations/${MIG}`);
    w.unmount();
  });

  it("names a stretch's steps as on the migration page and a child's steps as Activity does, with the migration link", async () => {
    const base = {
      id: OP,
      status: "running",
      state: "running",
      detail: null,
      failure_reason: null,
      warnings: null,
      node_id: NODE_A,
      node_name: "node-example-a",
      stack_id: STACK,
      stack_name: "app-example",
      requested_by: ADMIN.id,
      requested_by_name: ADMIN.username,
      copy_kind: null,
      retry_of: null,
      created_at: "2026-12-16T09:58:00Z",
      sent_at: null,
      started_at: "2026-12-16T09:58:06Z",
      finished_at: null,
      unknown_since: null,
      cancel_requested: false,
      duration_s: null,
      downtime_ms: null,
      migration_id: MIG,
      progress: null,
      result: null,
      copy: null,
      log_lines: 0,
      can_cancel: false,
      can_close: false,
    };
    const step = (name: string) => ({ name, state: "done", started_at: null, finished_at: null, duration_s: 1, message: null });
    mockApi({
      [`GET /operations/${OP}`]: { body: { ...base, type: "migration.switch", steps: [step("stop"), step("final_copy"), step("address_probe")] } },
      [`GET /operations/${OP}/logs`]: { body: { lines: [], last_seq: 0, finished: true } },
    });
    let { wrapper: w } = await mountAs(OperationView, OBSERVER, `/activity/${OP}`);
    expect(get(w, "operation-title").text()).toContain("Migration: switch");
    expect(get(w, "step-address_probe").text()).toContain("Check that the fixed addresses are free");
    expect(get(w, "step-stop").text()).toContain("Stop the stack on the old node");
    expect(get(w, "operation-migration").attributes("href")).toBe(`/migrations/${MIG}`);
    w.unmount();
    mockApi({
      [`GET /operations/${OP}`]: { body: { ...base, type: "migration.copy", steps: [step("prepare"), step("copy")] } },
      [`GET /operations/${OP}/logs`]: { body: { lines: [], last_seq: 0, finished: true } },
    });
    ({ wrapper: w } = await mountAs(OperationView, OBSERVER, `/activity/${OP}`));
    expect(get(w, "operation-title").text()).toContain("Copy the data");
    expect(get(w, "step-prepare").text()).not.toContain("Create networks and volumes");
    w.unmount();
  });
});
