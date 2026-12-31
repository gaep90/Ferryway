import { flushPromises } from "@vue/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Component } from "vue";
import type { ActivityDetail, ActivityOperation, ActivityStep, ActivityStepState } from "@/api/types";
import { BACKGROUND_HEADER } from "@/api/client";
import { useAuthStore } from "@/stores/auth";
import ActivityView from "@/views/ActivityView.vue";
import OperationView from "@/views/OperationView.vue";
import { KNOWN_REASONS, stepTexts } from "@/lib/activity";
import enCatalog from "@/i18n/locales/en";
import itCatalog from "@/i18n/locales/it";
import { ADMIN, type Call, mockApi, mountApp, OBSERVER, STEP_UP_REFUSED } from "./helpers";

const T0 = Date.parse("2026-12-10T10:00:00Z");
const OP = "0190a0b2-0000-7000-8000-0000000000e1";
const STACK = "0190a0b2-0000-7000-8000-0000000000c1";
const NODE = "0190a0b2-0000-7000-8000-0000000000a1";

const BASE_OP: ActivityOperation = {
  id: OP,
  type: "backup",
  status: "running",
  state: "running",
  detail: null,
  failure_reason: null,
  warnings: null,
  node_id: NODE,
  node_name: "node-example",
  stack_id: STACK,
  stack_name: "app-example",
  requested_by: ADMIN.id,
  requested_by_name: ADMIN.username,
  copy_kind: "manual",
  retry_of: null,
  created_at: "2026-12-10T09:58:00Z",
  sent_at: "2026-12-10T09:58:05Z",
  started_at: "2026-12-10T09:58:06Z",
  finished_at: null,
  unknown_since: null,
  cancel_requested: false,
  duration_s: null,
  downtime_ms: null,
};

const STEPS = [
  { name: "prepare", state: "done", started_at: null, finished_at: null, duration_s: 4, message: null },
  { name: "stop", state: "done", started_at: null, finished_at: null, duration_s: 3, message: null },
  { name: "copy", state: "running", started_at: null, finished_at: null, duration_s: null, message: null },
  { name: "start", state: "pending", started_at: null, finished_at: null, duration_s: null, message: null },
  { name: "health", state: "pending", started_at: null, finished_at: null, duration_s: null, message: null },
  { name: "metadata", state: "pending", started_at: null, finished_at: null, duration_s: null, message: null },
  { name: "close", state: "pending", started_at: null, finished_at: null, duration_s: null, message: null },
] as const;

function detail(patch: Partial<ActivityDetail> = {}): ActivityDetail {
  return {
    ...BASE_OP,
    steps: STEPS.map((s) => ({ ...s })),
    progress: {
      step: "copy",
      percent: 40,
      bytes_done: 4_000_000,
      total_bytes: 10_000_000,
      files_done: 12,
      total_files: 30,
      seconds_remaining: 75,
      at: "2026-12-10T10:00:00Z",
    },
    result: null,
    copy: null,
    log_lines: 2,
    can_cancel: true,
    can_close: false,
    ...patch,
  };
}

const line = (seq: number, text: string, level = "info") => ({ seq, at: "2026-12-10T10:00:00Z", level, text });

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval", "Date"], now: T0 });
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

async function mountAs(component: Component, user: typeof ADMIN | typeof OBSERVER, path: string, locale: "en" | "it" = "en") {
  const ctx = await mountApp(component, { path, locale });
  useAuthStore().setUser(user);
  await flushPromises();
  return ctx;
}

describe("Activity list", () => {
  it("lists operations with state as text, filters by state and refreshes every 5 s in the background", async () => {
    const finished: ActivityOperation = {
      ...BASE_OP,
      id: "0190a0b2-0000-7000-8000-0000000000e0",
      status: "failed",
      state: "failed",
      failure_reason: "downtime_limit",
      requested_by: "system",
      requested_by_name: "system",
      finished_at: "2026-12-09T10:10:00Z",
      duration_s: 600,
      downtime_ms: 125_000,
    };
    const api = mockApi({ "GET /operations": { body: { items: [BASE_OP, finished], next_cursor: null } } });
    const { wrapper: w } = await mountAs(ActivityView, OBSERVER, "/activity");

    expect(w.get(`[data-testid="activity-row-${OP}"]`).text()).toContain("Running");
    const row = w.get(`[data-testid="activity-row-${finished.id}"]`);
    expect(row.text()).toContain("Failed");
    expect(row.text()).toContain("Ferryway");
    expect(row.text()).toContain("10 min 00 s");
    expect(row.text()).toContain("2 min 05 s");

    const first = api.find("GET", "/operations");
    expect(first).toHaveLength(1);
    expect(first[0]!.headers[BACKGROUND_HEADER.toLowerCase()]).toBeUndefined();
    await vi.advanceTimersByTimeAsync(5000);
    const calls = api.find("GET", "/operations");
    expect(calls).toHaveLength(2);
    expect(calls[1]!.headers[BACKGROUND_HEADER.toLowerCase()]).toBe("1");

    // Backups started by hand are followed on the stack's page: listed here only when asked for.
    expect(calls[1]!.query.get("manual")).toBe("false");
    await w.get('[data-testid="filter-origin"]').setValue("manual");
    await flushPromises();
    expect(api.find("GET", "/operations").at(-1)!.query.get("manual")).toBe("true");
    await w.get('[data-testid="filter-origin"]').setValue("all");
    await flushPromises();
    expect(api.find("GET", "/operations").at(-1)!.query.get("manual")).toBeNull();

    await w.get('[data-testid="filter-state"]').setValue("unknown");
    await flushPromises();
    const last = api.find("GET", "/operations").at(-1)!;
    expect(last.query.get("state")).toBe("unknown");
    w.unmount();
  });

  it("keeps the stack scope from the address and loads older pages with the cursor", async () => {
    const older = { ...BASE_OP, id: "0190a0b2-0000-7000-8000-0000000000d9", state: "succeeded" as const, status: "succeeded" as const };
    const api = mockApi({
      "GET /operations": (call: Call) =>
        call.query.get("cursor")
          ? { body: { items: [older], next_cursor: null } }
          : { body: { items: [BASE_OP], next_cursor: OP } },
    });
    const { wrapper: w } = await mountAs(ActivityView, ADMIN, `/activity?stack_id=${STACK}&stack=app-example`);
    expect(w.get('[data-testid="filter-scope"]').text()).toBe("Stack: app-example");
    expect(api.find("GET", "/operations")[0]!.query.get("stack_id")).toBe(STACK);
    expect(api.find("GET", "/operations")[0]!.query.get("manual")).toBeNull(); // one stack: everything

    await w.get('[data-testid="activity-more"]').trigger("click");
    await flushPromises();
    expect(api.find("GET", "/operations").at(-1)!.query.get("cursor")).toBe(OP);
    expect(w.find(`[data-testid="activity-row-${older.id}"]`).exists()).toBe(true);
    expect(w.find('[data-testid="activity-more"]').exists()).toBe(false);
    w.unmount();
  });

  it("is in Italian with the same structure", async () => {
    mockApi({ "GET /operations": { body: { items: [{ ...BASE_OP, state: "unknown", status: "unknown" }], next_cursor: null } } });
    const { wrapper: w } = await mountAs(ActivityView, OBSERVER, "/activity", "it");
    expect(w.text()).toContain("Esito sconosciuto");
    w.unmount();
  });
});

describe("Step messages and reasons", () => {
  it("parses the central's codes and keeps a node's own text", () => {
    expect(stepTexts("definition_read_failed:3")).toEqual([{ kind: "step", key: "definition_read_failed", value: "3" }]);
    expect(stepTexts("unsafe_path:/var/lib")).toEqual([{ kind: "reason", key: "unsafe_path", value: "/var/lib" }]);
    expect(stepTexts("node_busy; central_checks").map((p) => p.kind)).toEqual(["step", "step"]);
    expect(stepTexts("stop: container wa-db did not stop")).toEqual([{ kind: "text", text: "stop: container wa-db did not stop" }]);
    expect(stepTexts(null)).toEqual([]);
  });

  it("has a text for every known reason in both languages", () => {
    for (const code of KNOWN_REASONS) {
      expect(enCatalog.activity.reasons[code], code).toBeTruthy();
      expect(itCatalog.activity.reasons[code], code).toBeTruthy();
    }
  });

  it("translates the central's step messages on the operation page", async () => {
    const steps = STEPS.map((s): ActivityStep => {
      if (s.name === "prepare") return { ...s, message: "central_checks; definition_read_failed:4" };
      if (s.name === "stop") return { ...s, message: "stop: container wa-db did not stop" };
      if (s.name === "metadata") return { ...s, state: "failed", message: "metadata_retry" };
      return { ...s };
    });
    mockApi({
      [`GET /operations/${OP}`]: { body: detail({ steps, failure_reason: "node_not_connected", state: "failed" }) },
      [`GET /operations/${OP}/logs`]: { body: { lines: [], last_seq: 0, finished: true } },
    });
    const { wrapper: w } = await mountAs(OperationView, OBSERVER, `/activity/${OP}`, "it");
    expect(w.get('[data-testid="step-prepare"]').text()).toContain("si usa la versione 4");
    expect(w.get('[data-testid="step-prepare"]').text()).not.toContain("central_checks");
    expect(w.get('[data-testid="step-stop"]').text()).toContain("stop: container wa-db did not stop");
    expect(w.get('[data-testid="step-metadata"]').text()).toContain("si riprova ogni 10 minuti");
    expect(w.get('[data-testid="operation-reason"]').text()).toContain("Il nodo si è scollegato");
    w.unmount();
  });
});

describe("Operation page", () => {
  it("shows steps, the progress as bytes read and polls the log with after_seq", async () => {
    const api = mockApi({
      [`GET /operations/${OP}`]: { body: detail() },
      [`GET /operations/${OP}/logs`]: [
        { body: { lines: [line(1, "stopping example-app-1"), line(2, "copy started")], last_seq: 2, finished: false } },
        { body: { lines: [line(3, "retrying upload", "warn")], last_seq: 3, finished: false } },
        { body: { lines: [], last_seq: 3, finished: false } },
      ],
    });
    const { wrapper: w } = await mountAs(OperationView, OBSERVER, `/activity/${OP}`);

    expect(w.get('[data-testid="operation-title"]').text()).toBe("Backup of app-example");
    expect(w.get('[data-testid="step-copy"]').text()).toContain("Running");
    expect(w.get('[data-testid="step-prepare"]').text()).toContain("4 s");
    const progress = w.get('[data-testid="operation-progress"]');
    expect(progress.text()).toContain("4 MB of 10 MB read");
    expect(progress.text()).toContain("12 of 30 files");
    expect(progress.text()).toContain("not what has already reached the destination");
    expect(w.get('[role="progressbar"]').attributes("aria-valuenow")).toBe("40");
    expect(w.get('[data-testid="operation-log"]').text()).toContain("copy started");
    // Time, level and text are separated by spaces (also when the log is copied).
    expect(w.get('[data-testid="operation-log"] p[data-level="info"]').element.textContent).toMatch(
      /\S INFO stopping example-app-1$/,
    );

    // Observers cannot act.
    expect(w.find('[data-testid="operation-cancel"]').exists()).toBe(false);

    await vi.advanceTimersByTimeAsync(2000);
    const logs = api.find("GET", `/operations/${OP}/logs`);
    expect(logs[0]!.query.get("after_seq")).toBe("0");
    expect(logs[0]!.query.get("level")).toBe("info");
    expect(logs[1]!.query.get("after_seq")).toBe("2");
    expect(logs[1]!.headers[BACKGROUND_HEADER.toLowerCase()]).toBe("1");
    expect(w.get('[data-testid="operation-log"]').text()).toContain("retrying upload");

    // A new level starts the log again from the first line.
    await w.get('[data-testid="log-level"]').setValue("warn");
    await flushPromises();
    const last = api.find("GET", `/operations/${OP}/logs`).at(-1)!;
    expect(last.query.get("after_seq")).toBe("0");
    expect(last.query.get("level")).toBe("warn");
    w.unmount();
  });

  it("stops polling a finished operation once its log is complete and shows the result", async () => {
    const done = detail({
      steps: STEPS.map((s): ActivityStep => ({ ...s, state: s.name === "health" ? "failed" : "done" })),
      status: "failed",
      state: "failed",
      failure_reason: "restart_unhealthy",
      finished_at: "2026-12-10T10:05:00Z",
      duration_s: 300,
      downtime_ms: 42_000,
      progress: null,
      can_cancel: false,
      result: {
        outcome: "failed",
        failure: "restart_unhealthy",
        unreadable: ["/data/volumes/example/locked-0"],
        unreadable_count: 3,
        warnings: ["restart_unhealthy"],
        full_check: "hidden_change",
      },
      copy: {
        id: "0190a0b2-0000-7000-8000-0000000000f1",
        data_snapshot_id: "a".repeat(64),
        meta_snapshot_id: null,
        status: "meta_pending",
        complete: false,
        size_bytes: 2048,
        data_added_bytes: 1024,
      },
    });
    const api = mockApi({
      [`GET /operations/${OP}`]: { body: done },
      [`GET /operations/${OP}/logs`]: [
        { body: { lines: [line(1, "health check failed", "error")], last_seq: 1, finished: true } },
        { body: { lines: [], last_seq: 1, finished: true } },
        // Stored just after the result: still shown.
        { body: { lines: [line(2, "late line after the result")], last_seq: 2, finished: true } },
        { body: { lines: [], last_seq: 2, finished: true } },
      ],
    });
    const { wrapper: w } = await mountAs(OperationView, ADMIN, `/activity/${OP}`);
    expect(w.get('[data-testid="operation-state"]').text()).toBe("Failed");
    expect(w.get('[data-testid="operation-reason"]').text()).toContain("The copy is valid");
    expect(w.get('[data-testid="operation-downtime"]').text()).toBe("42 s");
    expect(w.get('[data-testid="result-snapshot"]').text()).toBe("aaaaaaaaaaaa");
    expect(w.get('[data-testid="result-complete"]').text()).toBe("Incomplete");
    expect(w.get('[data-testid="result-full-check"]').text()).toContain("A file had changed without a new date or size.");
    expect(w.get('[data-testid="result-unreadable"]').text()).toContain("Files that could not be read (3)");
    expect(w.get('[data-testid="result-unreadable"]').text()).toContain("2 more not listed.");
    expect(w.find('[data-testid="operation-progress"]').exists()).toBe(false);
    expect(w.find('[data-testid="operation-cancel"]').exists()).toBe(false);

    await vi.advanceTimersByTimeAsync(30_000);
    // Three empty reads after the last line find the end; afterwards the page stops asking.
    expect(w.text()).toContain("late line after the result");
    expect(api.find("GET", `/operations/${OP}/logs`)).toHaveLength(6);
    expect(api.find("GET", `/operations/${OP}`)).toHaveLength(6);
    w.unmount();
  });

  it("keeps polling a finished backup while the central's metadata step still runs", async () => {
    // The agent's result makes the operation final; the metadata snapshot follows (seen in the
    // end-to-end test): the page must not idle with that step shown as running.
    const steps = (metadata: "running" | "done"): ActivityStep[] =>
      STEPS.map((s) => {
        const state: ActivityStepState = s.name === "metadata" ? metadata : s.name === "close" && metadata === "running" ? "pending" : "done";
        return { ...s, state };
      });
    const final = { status: "succeeded", state: "succeeded", progress: null, can_cancel: false, finished_at: "2026-12-10T10:05:00Z" } as const;
    const running = detail({ ...final, steps: steps("running") });
    const finished = detail({ ...final, steps: steps("done") });
    const api = mockApi({
      [`GET /operations/${OP}`]: [...Array(6).fill({ body: running }), { body: finished }],
      [`GET /operations/${OP}/logs`]: { body: { lines: [], last_seq: 0, finished: true } },
    });
    const { wrapper: w } = await mountAs(OperationView, ADMIN, `/activity/${OP}`);
    await vi.advanceTimersByTimeAsync(20_000);
    // The log was complete after three empty reads, yet the operation is read until the
    // metadata step ends (7 reads), then the page stops asking.
    expect(api.find("GET", `/operations/${OP}`)).toHaveLength(7);
    expect(w.get('[data-testid="step-metadata"]').text()).toContain("Done");
    await vi.advanceTimersByTimeAsync(20_000);
    expect(api.find("GET", `/operations/${OP}`)).toHaveLength(7);
    w.unmount();
  });

  it("cancels after confirmation (admin)", async () => {
    const api = mockApi({
      [`GET /operations/${OP}`]: [{ body: detail() }, { body: detail({ cancel_requested: true, can_cancel: false }) }],
      [`GET /operations/${OP}/logs`]: { body: { lines: [], last_seq: 0, finished: false } },
      [`POST /operations/${OP}/cancel`]: { body: { id: OP, state: "running" } },
    });
    const { wrapper: w } = await mountAs(OperationView, ADMIN, `/activity/${OP}`);
    await w.get('[data-testid="operation-cancel"]').trigger("click");
    await flushPromises();
    expect(api.find("POST", `/operations/${OP}/cancel`)).toHaveLength(0);
    await w.get('[data-testid="cancel-confirm"]').trigger("click");
    await flushPromises();
    expect(api.find("POST", `/operations/${OP}/cancel`)).toHaveLength(1);
    expect(w.get('[data-testid="operation-notice"]').text()).toBe("Cancel requested.");
    expect(w.text()).toContain("The node restarts the stack and reports the outcome.");
    expect(w.find('[data-testid="operation-cancel"]').exists()).toBe(false);
    w.unmount();
  });

  it("closes an unknown operation as failed with the typed stack name and a step-up code", async () => {
    const unknown = detail({
      status: "unknown",
      state: "unknown",
      unknown_since: "2026-12-10T08:00:00Z",
      progress: null,
      can_cancel: true,
      can_close: true,
    });
    const api = mockApi({
      [`GET /operations/${OP}`]: { body: unknown },
      [`GET /operations/${OP}/logs`]: { body: { lines: [], last_seq: 0, finished: false } },
      [`POST /operations/${OP}/close`]: [STEP_UP_REFUSED, { body: { id: OP, state: "failed" } }],
    });
    const { wrapper: w } = await mountAs(OperationView, ADMIN, `/activity/${OP}`);
    expect(w.get('[data-testid="operation-unknown"]').text()).toContain("has not reported since");
    expect(w.find('[data-testid="operation-progress"]').exists()).toBe(false);

    await w.get('[data-testid="operation-close"]').trigger("click");
    await flushPromises();
    await w.get('[data-testid="typed-name"]').setValue("app-exampl");
    w.get('[data-testid="typed-submit"]').element.closest("form")!.dispatchEvent(new Event("submit"));
    await flushPromises();
    expect(w.text()).toContain("The name does not match app-example.");
    expect(api.find("POST", `/operations/${OP}/close`)).toHaveLength(0);

    await w.get('[data-testid="typed-name"]').setValue("app-example");
    w.get('[data-testid="typed-submit"]').element.closest("form")!.dispatchEvent(new Event("submit"));
    await flushPromises();

    const submitCode = async (code: string) => {
      await w.get('[data-testid="totp-input"]').setValue(code);
      w.get('[data-testid="stepup-submit"]').element.closest("form")!.dispatchEvent(new Event("submit"));
      await flushPromises();
    };
    await submitCode("111111");
    expect(w.find('[data-testid="totp-input"]').exists()).toBe(true);
    await submitCode("222222");
    const calls = api.find("POST", `/operations/${OP}/close`);
    expect(calls).toHaveLength(2);
    expect(calls[1]!.body).toEqual({ name: "app-example" });
    expect(calls[1]!.headers["x-ferryway-totp"]).toBe("222222");
    expect(w.get('[data-testid="operation-notice"]').text()).toBe("Operation closed as failed.");
    w.unmount();
  });

  it("says when the operation no longer exists", async () => {
    mockApi({ [`GET /operations/${OP}`]: { status: 404, body: { detail: "operation not found", code: "not_found" } } });
    const { wrapper: w } = await mountAs(OperationView, OBSERVER, `/activity/${OP}`);
    expect(w.get('[data-testid="operation-not-found"]').text()).toContain("kept for 180 days");
    w.unmount();
  });
});

describe("restore operations (stage 10)", () => {
  const PARENT = "0190a0b2-0000-7000-8000-0000000000e9";
  const PLAN = "0190a0b2-0000-7000-8000-0000000000f1";

  it("names the restore types and links a child to its restore and its parent", async () => {
    const child = detail({ type: "stack.stop", copy_kind: null, steps: [], progress: null, parent_id: PARENT, restore_id: PLAN });
    mockApi({
      [`GET /operations/${OP}`]: { body: child },
      [`GET /operations/${OP}/logs`]: { body: { lines: [], last_seq: 0, finished: true } },
    });
    const { wrapper: w } = await mountAs(OperationView, OBSERVER, `/activity/${OP}`);
    expect(w.get('[data-testid="operation-title"]').text()).toBe("Stop the stack of app-example");
    expect(w.get('[data-testid="operation-restore"]').attributes("href")).toBe(`/restores/${PLAN}`);
    expect(w.get('[data-testid="operation-parent"]').attributes("href")).toBe(`/activity/${PARENT}`);
    w.unmount();
  });

  it("shows the restore parent in the list with a link to its restore page", async () => {
    const parent: ActivityOperation = { ...BASE_OP, id: PARENT, type: "restore", copy_kind: null, restore_id: PLAN };
    mockApi({ "GET /operations": { body: { items: [parent, BASE_OP], next_cursor: null } } });
    const { wrapper: w } = await mountAs(ActivityView, OBSERVER, "/activity", "it");
    const row = w.get(`[data-testid="activity-row-${PARENT}"]`);
    expect(row.text()).toContain("Ripristino");
    expect(w.get(`[data-testid="activity-restore-${PARENT}"]`).attributes("href")).toBe(`/restores/${PLAN}`);
    expect(w.find(`[data-testid="activity-restore-${OP}"]`).exists()).toBe(false);
    w.unmount();
  });

  it("names a restore parent's steps as its progress page does", async () => {
    const parent = detail({
      id: OP,
      type: "restore",
      copy_kind: null,
      progress: null,
      restore_id: PLAN,
      steps: [{ name: "safety_copy", state: "done", started_at: null, finished_at: null, duration_s: 4, message: null }],
    });
    mockApi({
      [`GET /operations/${OP}`]: { body: parent },
      [`GET /operations/${OP}/logs`]: { body: { lines: [], last_seq: 0, finished: true } },
    });
    const { wrapper: w } = await mountAs(OperationView, OBSERVER, `/activity/${OP}`);
    expect(w.get('[data-testid="step-safety_copy"]').text()).toContain("Safety copy");
    w.unmount();
  });
});

describe("Activity list, filters and older pages", () => {
  const row = (n: number): ActivityOperation => ({ ...BASE_OP, id: `0190a0b2-0000-7000-8000-00000000010${n}` });
  const shownRows = (w: Awaited<ReturnType<typeof mountAs>>["wrapper"]) =>
    w.findAll('[data-testid^="activity-row-"]').map((r) => Number(r.attributes("data-testid")!.at(-1)));

  it("keeps the rows that a newer operation pushes off the first page", async () => {
    let first = [row(3), row(2)];
    mockApi({
      "GET /operations": (call) => ({
        body: call.query.get("cursor") ? { items: [row(1)], next_cursor: null } : { items: first, next_cursor: "c1" },
      }),
    });
    const { wrapper: w } = await mountAs(ActivityView, OBSERVER, "/activity");
    await w.get('[data-testid="activity-more"]').trigger("click");
    await flushPromises();
    expect(shownRows(w)).toEqual([3, 2, 1]);
    first = [row(4), row(3)];
    await vi.advanceTimersByTimeAsync(5000);
    expect(shownRows(w)).toEqual([4, 3, 2, 1]);
    w.unmount();
  });

  it("clears the stack and the state with one press", async () => {
    mockApi({ "GET /operations": { body: { items: [], next_cursor: null } } });
    const { wrapper: w, router } = await mountAs(ActivityView, OBSERVER, `/activity?stack_id=${STACK}&stack=app-example&state=failed`);
    await w.get('[data-testid="filter-reset"]').trigger("click");
    await flushPromises();
    expect(router.currentRoute.value.query).toEqual({});
    w.unmount();
  });
});

describe("Operation page, other operations", () => {
  it("shows the log lines of an operation that is not a backup", async () => {
    mockApi({
      [`GET /operations/${OP}`]: { body: detail({ type: "repository.prune", copy_kind: null, progress: null, steps: [], state: "failed" }) },
      [`GET /operations/${OP}/logs`]: [{ body: { lines: [line(1, "repository is locked", "error")], last_seq: 1, finished: true } }, { body: { lines: [], last_seq: 1, finished: true } }],
    });
    const { wrapper: w } = await mountAs(OperationView, OBSERVER, `/activity/${OP}`);
    expect(w.get('[data-testid="operation-log"]').text()).toContain("repository is locked");
    w.unmount();
  });
});

describe("destination change operations (owner decision of 11 Dec)", () => {
  for (const [code, en, it_] of [
    ["interrupted", "before the move could start", "prima che lo spostamento potesse partire"],
    ["link_changed", "changed by another request", "cambiata da un'altra richiesta"],
    ["recovery_hold", "closed without touching either destination", "chiuso senza toccare"],
  ] as const) {
    it(`explains the reason ${code} of a move in both languages`, async () => {
      const failed = detail({ type: "destination.change", copy_kind: null, progress: null, state: "failed", failure_reason: code });
      for (const [lang, text] of [
        ["en", en],
        ["it", it_],
      ] as const) {
        mockApi({
          [`GET /operations/${OP}`]: { body: failed },
          [`GET /operations/${OP}/logs`]: { body: { lines: [], last_seq: 0, finished: true } },
        });
        const { wrapper: w } = await mountAs(OperationView, OBSERVER, `/activity/${OP}`, lang);
        expect(w.get('[data-testid="operation-reason"]').text()).toContain(text);
        expect(w.get('[data-testid="operation-reason"]').text()).not.toContain("agent or the node");
        w.unmount();
      }
    });
  }

  it("keeps the shared text of interrupted for a backup", async () => {
    mockApi({
      [`GET /operations/${OP}`]: { body: detail({ state: "failed", failure_reason: "interrupted" }) },
      [`GET /operations/${OP}/logs`]: { body: { lines: [], last_seq: 0, finished: true } },
    });
    const { wrapper: w } = await mountAs(OperationView, OBSERVER, `/activity/${OP}`);
    expect(w.get('[data-testid="operation-reason"]').text()).toContain("The agent or the node restarted");
    w.unmount();
  });

  it("cancels a move with its own words and explains a refusal once the copies have moved", async () => {
    const move = detail({ type: "destination.change", copy_kind: null, progress: null, steps: [] });
    const api = mockApi({
      [`GET /operations/${OP}`]: { body: move },
      [`GET /operations/${OP}/logs`]: { body: { lines: [], last_seq: 0, finished: false } },
      [`POST /operations/${OP}/cancel`]: { status: 409, body: { detail: "too late", code: "too_late" } },
    });
    const { wrapper: w } = await mountAs(OperationView, ADMIN, `/activity/${OP}`);
    await w.get('[data-testid="operation-cancel"]').trigger("click");
    await flushPromises();
    expect(w.text()).toContain("The move stops.");
    expect(w.text()).not.toContain("the node stops the copy");
    await w.get('[data-testid="cancel-confirm"]').trigger("click");
    await flushPromises();
    expect(api.find("POST", `/operations/${OP}/cancel`)).toHaveLength(1);
    expect(w.get('[data-testid="operation-notice"]').text()).toContain("The copies have already moved");
    w.unmount();
  });
});
