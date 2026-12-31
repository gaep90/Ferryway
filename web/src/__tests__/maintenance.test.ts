import { flushPromises } from "@vue/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MaintenanceState, RepositoryMaintenance, RetentionCopy, StackRetention } from "@/api/maintenance";
import type { ActivityDetail, StackDetail } from "@/api/types";
import { messages } from "@/i18n";
import { parseCounts, reasonMessage } from "@/lib/maintenance";
import { useAuthStore } from "@/stores/auth";
import DestinationsView from "@/views/DestinationsView.vue";
import ProtectionView from "@/views/ProtectionView.vue";
import OperationView from "@/views/OperationView.vue";
import StackDetailView from "@/views/StackDetailView.vue";
import { ADMIN, mockApi, mountApp, OBSERVER } from "./helpers";
import { COMPOSE_DETAIL } from "./stack-fixtures";

const T0 = Date.parse("2026-12-10T10:00:00Z");
const ID = COMPOSE_DETAIL.id;
const BASE = `/stacks/${ID}`;
const STACK: StackDetail = { ...COMPOSE_DETAIL, max_downtime_minutes: 30, health_timeout_minutes: 5 };
const REPO = "0190a0b2-0000-7000-8000-0000000000b1";
const OP = "0190a0b2-0000-7000-8000-0000000000e1";

function copy(n: number, extra: Partial<RetentionCopy> = {}): RetentionCopy {
  return {
    id: `0190a0b2-0000-7000-8000-0000000000f${n}`,
    operation_id: null,
    repository_id: REPO,
    kind: "scheduled",
    snapshot_time: `2026-12-0${n}T02:30:00Z`,
    created_at: `2026-12-0${n}T02:31:00Z`,
    complete: true,
    unreadable_count: 0,
    status: "ok",
    pinned: false,
    pin_note: null,
    retention_reasons: [],
    retention_state: "kept",
    warnings: [],
    ...extra,
  };
}

const COPIES = [
  copy(3, { retention_reasons: [{ rule: "daily", period: "2026-12-03" }, { rule: "most_recent", period: null }] }),
  copy(2, { pinned: true, pin_note: "audit", retention_reasons: [{ rule: "pinned", period: null }] }),
  copy(1, { retention_state: "to_forget", complete: false, status: "meta_pending" }),
];
const RETENTION: StackRetention = {
  policy: { keep_last: 0, daily: 7, weekly: 4, monthly: 6, yearly: 0 },
  source: "default",
  default: { keep_last: 0, daily: 7, weekly: 4, monthly: 6, yearly: 0 },
};

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval", "Date"], now: T0 });
});
afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

async function submit(w: { get: (s: string) => { element: Element } }, testid: string) {
  w.get(`[data-testid="${testid}"]`).element.closest("form")!.dispatchEvent(new Event("submit"));
  await flushPromises();
}

async function openRetention(user: typeof ADMIN | typeof OBSERVER, extra: Record<string, unknown> = {}) {
  const mock = mockApi({
    [`GET ${BASE}`]: { body: STACK },
    [`GET ${BASE}/retention`]: { body: RETENTION },
    [`GET ${BASE}/copies`]: { body: COPIES },
    [`POST ${BASE}/retention/preview`]: { body: { keep: [], forget: [], deferred: [], newly_forgotten: [] } },
    ...(extra as object),
  });
  const ctx = await mountApp(StackDetailView, { path: `/stacks/${ID}` });
  useAuthStore().setUser(user);
  await flushPromises();
  await ctx.wrapper.get('[data-testid="tab-retention"]').trigger("click");
  await flushPromises();
  return { ...ctx, mock };
}

async function typeCounts(w: Awaited<ReturnType<typeof openRetention>>["wrapper"], values: Record<string, string>) {
  for (const [field, value] of Object.entries(values)) {
    await w.get(`[data-testid="retention-${field}"]`).setValue(value);
  }
  await vi.advanceTimersByTimeAsync(400);
  await flushPromises();
}

describe("stack page: retention", () => {
  it("shows why each copy is kept, as text, and what goes at the next cleanup", async () => {
    const { wrapper: w } = await openRetention(ADMIN);
    expect(w.get('[data-testid="retention-periods-hint"]').text()).toContain("the 7 most recent days that have a copy");
    const rows = w.findAll('[data-testid^="retention-copy-"]');
    expect(rows).toHaveLength(3);
    expect(rows[0]!.text()).toContain("daily 2026-12-03");
    expect(rows[0]!.text()).toContain("most recent");
    expect(rows[1]!.text()).toContain("pinned");
    expect(rows[1]!.text()).toContain("audit");
    expect(rows[2]!.text()).toContain("Removed at the next cleanup");
    expect(rows[2]!.text()).toContain("Incomplete");
    expect(rows[2]!.text()).toContain("Metadata pending");
    w.unmount();
  });

  it("asks for the typed name only when the new rules remove copies kept today", async () => {
    const forget = [COPIES[2]!.id, COPIES[1]!.id];
    const { wrapper: w, mock } = await openRetention(ADMIN, {
      [`POST ${BASE}/retention/preview`]: { body: { keep: [], forget, deferred: [], newly_forgotten: [COPIES[1]!.id] } },
      [`PUT ${BASE}/retention`]: { body: { ...RETENTION, source: "stack", policy: { ...RETENTION.policy, keep_last: 1 } } },
    });
    await w.get('[data-testid="retention-use-default"]').setValue(false);
    await typeCounts(w, { keep_last: "1", daily: "0", weekly: "0", monthly: "0" });
    expect(w.get('[data-testid="retention-preview"]').text()).toContain("0 copies stay and 2 are removed");
    expect(w.get('[data-testid="retention-newly"]').text()).toContain("1 of them are kept today");
    await submit(w, "retention-save");
    await flushPromises();
    expect(mock.find("PUT", `${BASE}/retention`)).toHaveLength(0);
    await w.get('[data-testid="typed-name"]').setValue("wrong");
    await w.get('[data-testid="typed-submit"]').trigger("click");
    await flushPromises();
    expect(mock.find("PUT", `${BASE}/retention`)).toHaveLength(0);
    await w.get('[data-testid="typed-name"]').setValue(STACK.name);
    await w.get('[data-testid="typed-submit"]').trigger("click");
    await flushPromises();
    const [put] = mock.find("PUT", `${BASE}/retention`);
    expect(put?.body).toEqual({ keep_last: 1, daily: 0, weekly: 0, monthly: 0, yearly: 0, name: STACK.name });
    expect(w.get('[data-testid="retention-saved"]').text()).toContain("at the next cleanup");
    w.unmount();
  });

  it("saves without the name when nothing kept today goes, refuses invalid counts, applies now", async () => {
    const { wrapper: w, mock } = await openRetention(ADMIN, {
      [`PUT ${BASE}/retention`]: { body: { ...RETENTION, source: "stack" } },
      [`POST ${BASE}/retention/apply`]: { status: 202, body: { operation_id: OP } },
    });
    await w.get('[data-testid="retention-use-default"]').setValue(false);
    await typeCounts(w, { keep_last: "0", daily: "0", weekly: "0", monthly: "0", yearly: "0" });
    expect(w.find('[data-testid="retention-invalid"]').exists()).toBe(true);
    await typeCounts(w, { daily: "1001" });
    expect(w.find('[data-testid="retention-invalid"]').exists()).toBe(true);
    await typeCounts(w, { daily: "14" });
    expect(w.find('[data-testid="retention-invalid"]').exists()).toBe(false);
    await submit(w, "retention-save");
    await flushPromises();
    expect(mock.find("PUT", `${BASE}/retention`)[0]?.body).toEqual({ keep_last: 0, daily: 14, weekly: 0, monthly: 0, yearly: 0 });
    await w.get('[data-testid="retention-apply"]').trigger("click");
    await flushPromises();
    expect(w.get('[data-testid="retention-applied"]').text()).toContain("Cleanup started");
    w.unmount();
  });

  it("pins with a note and deletes with the typed name and a step-up code", async () => {
    const target = COPIES[0]!;
    const { wrapper: w, mock } = await openRetention(ADMIN, {
      [`POST /copies/${target.id}/pin`]: { body: { id: target.id, pinned: true, pin_note: "keep" } },
      [`DELETE /copies/${target.id}`]: { status: 409, body: { detail: "protected", code: "copy_protected" } },
    });
    await w.get(`[data-testid="copy-pin-${target.id}"]`).trigger("click");
    await w.get('[data-testid="pin-note"]').setValue("keep");
    await submit(w, "pin-save");
    await flushPromises();
    expect(mock.find("POST", `/copies/${target.id}/pin`)[0]?.body).toEqual({ note: "keep" });
    await w.get(`[data-testid="copy-delete-${target.id}"]`).trigger("click");
    await w.get('[data-testid="typed-name"]').setValue(STACK.name);
    await w.get('[data-testid="typed-submit"]').trigger("click");
    await flushPromises();
    await w.get('[data-testid="totp-input"]').setValue("123456");
    await submit(w, "stepup-submit");
    await flushPromises();
    const [del] = mock.find("DELETE", `/copies/${target.id}`);
    expect(del?.body).toEqual({ name: STACK.name });
    expect(del?.headers["x-ferryway-totp"]).toBe("123456");
    expect(w.get('[data-testid="copies-action-error"]').text()).toContain("the last successful copy or the last copy with data");
    w.unmount();
  });

  it("observers read the rules and copies without actions", async () => {
    const { wrapper: w } = await openRetention(OBSERVER);
    expect(w.find('[data-testid="retention-save"]').exists()).toBe(false);
    expect(w.find(`[data-testid="copy-delete-${COPIES[0]!.id}"]`).exists()).toBe(false);
    expect(w.find('[data-testid="retention-readonly"]').exists()).toBe(true);
    w.unmount();
  });
});

const REPOS: RepositoryMaintenance[] = [
  {
    target: `repository:${REPO}`,
    kind: "repository",
    repository_id: REPO,
    destination_id: "0190a0b2-0000-7000-8000-0000000000d1",
    destination_name: "nas-example",
    stack_id: ID,
    stack_name: "example",
    status: "check_failed",
    to_verify: true,
    check_subset_next: 3,
    subsets_done: 2,
    check_subsets: 8,
    last_full_read_at: null,
    last_check_at: "2026-12-06T04:10:00Z",
    last_check_outcome: "errors",
    last_check_detail: { reason: "check_errors", num_errors: 2, subset: 3, of: 8 },
    last_prune_at: "2026-12-06T04:05:00Z",
    last_prune_outcome: "done",
    last_prune_detail: null,
    last_forget_at: "2026-12-06T04:01:00Z",
    unknown_open: 1,
  },
];

describe("stack page: retention, a stack with its own rules", () => {
  const own: StackRetention = { ...RETENTION, source: "stack", policy: { keep_last: 3, daily: 0, weekly: 2, monthly: 0, yearly: 0 } };

  it("opens with the stack's rules, not with the installation default", async () => {
    const { wrapper: w } = await openRetention(ADMIN, { [`GET ${BASE}/retention`]: { body: own } });
    expect((w.get('[data-testid="retention-use-default"]').element as HTMLInputElement).checked).toBe(false);
    expect((w.get('[data-testid="retention-keep_last"]').element as HTMLInputElement).value).toBe("3");
    w.unmount();
  });

  it("asks for the name when the central wants it although the preview did not", async () => {
    const { wrapper: w } = await openRetention(ADMIN, {
      [`GET ${BASE}/retention`]: { body: own },
      [`PUT ${BASE}/retention`]: { status: 422, body: { code: "typed_name_required" } },
    });
    await typeCounts(w, { keep_last: "1" });
    await submit(w, "retention-save");
    expect(w.find('[data-testid="typed-name"]').exists()).toBe(true);
    w.unmount();
  });

  it("shows a refused pin inside its dialog", async () => {
    const { wrapper: w } = await openRetention(ADMIN, {
      [`POST /copies/${COPIES[0]!.id}/pin`]: { status: 409, body: { code: "copy_gone" } },
    });
    await w.get(`[data-testid="copy-pin-${COPIES[0]!.id}"]`).trigger("click");
    await submit(w, "pin-save");
    expect(w.find('[data-testid="pin-error"]').exists()).toBe(true);
    w.unmount();
  });
});

describe("destinations page: repositories that are not ready", () => {
  it("names the real state and reads everything in the background", async () => {
    const mock = mockApi({
      "GET /destinations": { body: [] },
      "GET /maintenance/repositories": { body: [{ ...REPOS[0]!, status: "unreachable", to_verify: false }] },
      "GET /unknown-snapshots": { body: [] },
    });
    const { wrapper: w } = await mountApp(DestinationsView, { path: "/destinations" });
    useAuthStore().setUser(ADMIN);
    await flushPromises();
    expect(w.get('[data-testid="repo-maintenance-example"]').text()).toContain("Unreachable");
    expect(w.get('[data-testid="repo-maintenance-example"]').text()).not.toContain("Ready");
    await vi.advanceTimersByTimeAsync(60_000);
    const calls = mock.find("GET", "/unknown-snapshots");
    expect(calls.length).toBeGreaterThan(1);
    for (const c of calls.slice(1)) expect(c.headers["x-ferryway-background"]).toBe("1");
    w.unmount();
  });
});

describe("destinations page: maintenance of the repositories", () => {
  it("shows to verify with its explanation, the check subset and unknown copies as plain text", async () => {
    const mock = mockApi({
      "GET /destinations": { body: [] },
      "GET /maintenance/repositories": { body: REPOS },
      "GET /unknown-snapshots": {
        body: [
          {
            id: "0190a0b2-0000-7000-8000-0000000000c1",
            repository_id: REPO,
            stack_id: ID,
            stack_name: "example",
            snapshot_id: "ab".repeat(32),
            snapshot_time: "2026-05-05T03:00:00Z",
            hostname: "<b>host</b>",
            tags: ["fw-kind=data"],
            paths: ["/data"],
            first_seen_at: "2026-12-06T04:01:00Z",
            last_seen_at: "2026-12-06T04:01:00Z",
            state: "open",
          },
        ],
      },
      [`POST /repositories/${REPO}/prune`]: { status: 202, body: { operation_id: OP } },
    });
    const { wrapper: w } = await mountApp(DestinationsView, { path: "/destinations" });
    useAuthStore().setUser(ADMIN);
    await flushPromises();
    expect(w.get('[data-testid="repo-to-verify"]').text()).toBe("To verify");
    expect(w.get('[data-testid="repo-to-verify-help"]').text()).toContain("Backups go on");
    expect(w.get('[data-testid="repo-check-line"]').text()).toContain("part 3 of 8");
    expect(w.get('[data-testid="repo-check-line"]').text()).toContain("errors in the data");
    expect(w.text()).toContain("Full read in progress: 2 of 8");
    const unknown = w.get('[data-testid="unknown-abababababab"]');
    expect(unknown.text()).toContain("<b>host</b>");
    expect(unknown.find("b").exists()).toBe(false);
    // A prune of a repository to verify asks for the typed name and sends force.
    await w.get('[data-testid="repo-prune-example"]').trigger("click");
    await w.get('[data-testid="typed-name"]').setValue("example");
    await w.get('[data-testid="typed-submit"]').trigger("click");
    await flushPromises();
    expect(mock.find("POST", `/repositories/${REPO}/prune`)[0]?.body).toEqual({ force: true, name: "example" });
    w.unmount();
  });
});

const STATE: MaintenanceState = {
  window: { weekday: 6, at: "05:00", time_zone: "Europe/Rome" },
  next_window_at: "2026-12-13T04:00:00Z",
  current_pass: null,
  passes: [
    {
      id: "0190a0b2-0000-7000-8000-0000000000a1",
      trigger: "late",
      state: "incomplete",
      window_at: "2026-12-06T04:00:00Z",
      created_at: "2026-12-06T09:10:00Z",
      started_at: "2026-12-06T09:10:00Z",
      finished_at: "2026-12-07T09:10:00Z",
      total: 3,
      done: 2,
      deferred: 1,
      failed: 0,
      skipped: 1,
      merged_windows: 0,
    },
  ],
  counts: { to_verify: 1, not_checked_14d: 0, prune_failed: 0, unknown_copies: 1 },
};

describe("settings: maintenance", () => {
  it("saves the window, lists the stacks a new default affects, runs maintenance now", async () => {
    const mock = mockApi({
      "GET /maintenance": { body: STATE },
      "GET /retention/default": { body: { policy: RETENTION.default, stacks: [] } },
      "POST /retention/default/preview": { body: { policy: RETENTION.default, stacks: [{ stack_id: ID, stack_name: "example", would_forget: 4 }] } },
      "PUT /retention/default": { body: { policy: { ...RETENTION.default, daily: 3 }, stacks: [] } },
      "PUT /maintenance/window": { body: { ...STATE, window: { ...STATE.window, weekday: 2, at: "03:15" } } },
      "POST /maintenance/run": { status: 409, body: { detail: "running", code: "pass_running" } },
    });
    const { wrapper: w } = await mountApp(ProtectionView, { path: "/protection" });
    useAuthStore().setUser(ADMIN);
    await flushPromises();
    const panel = w.get('[data-testid="maintenance-settings"]');
    expect(panel.text()).toContain("Europe/Rome");
    expect(panel.get('[data-testid="maintenance-passes"]').text()).toContain("Late window");
    expect(panel.get('[data-testid="maintenance-passes"]').text()).toContain("Incomplete");
    await panel.get('[data-testid="window-day"]').setValue("2");
    await panel.get('[data-testid="window-time"]').setValue("03:15");
    await submit(panel, "window-save");
    await flushPromises();
    expect(mock.find("PUT", "/maintenance/window")[0]?.body).toEqual({ weekday: 2, at: "03:15" });
    await panel.get('[data-testid="default-daily"]').setValue("3");
    await submit(panel, "default-save");
    await flushPromises();
    expect(w.get('[data-testid="default-affected"]').text()).toContain("example: 4 copies removed");
    await w.get('[data-testid="default-confirm"]').trigger("click");
    await flushPromises();
    expect(mock.find("PUT", "/retention/default")[0]?.body).toEqual({ ...RETENTION.default, daily: 3 });
    await panel.get('[data-testid="maintenance-run"]').trigger("click");
    await flushPromises();
    expect(panel.get('[data-testid="maintenance-error"]').text()).toContain("already running");
    w.unmount();
  });
});

describe("maintenance helpers and catalogs", () => {
  it("parses counts like the central", () => {
    const form = { keep_last: "0", daily: "7", weekly: "4", monthly: "6", yearly: "0" };
    expect(parseCounts(form)).toEqual({ keep_last: 0, daily: 7, weekly: 4, monthly: 6, yearly: 0 });
    expect(parseCounts({ ...form, daily: "0", weekly: "0", monthly: "0" })).toBeNull();
    expect(parseCounts({ ...form, daily: "1001" })).toBeNull();
    expect(parseCounts({ ...form, daily: "-1" })).toBeNull();
    expect(parseCounts({ ...form, daily: "2.5" })).toBeNull();
  });

  it("has every reason in both languages", () => {
    for (const rule of ["keep_last", "daily", "weekly", "monthly", "yearly", "most_recent", "last_successful", "last_with_data", "pinned", "pre_restore", "migration_pending", "in_use", "odd"]) {
      const key = reasonMessage({ rule, period: null }).key.split(".");
      for (const locale of ["en", "it"] as const) {
        const value = key.reduce<unknown>((o, p) => (o as Record<string, unknown>)[p], messages[locale]);
        expect(typeof value).toBe("string");
      }
    }
  });
});

describe("operation page: a maintenance job of the central", () => {
  it("names the job, its steps and the reason, and shows the node as the central", async () => {
    const job: ActivityDetail = {
      id: OP,
      type: "maintenance",
      status: "failed",
      state: "failed",
      detail: null,
      failure_reason: "check_errors",
      warnings: null,
      node_id: null,
      node_name: null,
      stack_id: ID,
      stack_name: "example",
      requested_by: "system",
      requested_by_name: "system",
      copy_kind: null,
      retry_of: null,
      created_at: "2026-12-06T04:00:00Z",
      sent_at: null,
      started_at: "2026-12-06T04:00:01Z",
      finished_at: "2026-12-06T04:20:00Z",
      unknown_since: null,
      cancel_requested: false,
      duration_s: 1199,
      downtime_ms: null,
      steps: [
        { name: "forget", state: "done", started_at: null, finished_at: null, duration_s: null, message: null },
        { name: "prune", state: "done", started_at: null, finished_at: null, duration_s: null, message: null },
        { name: "check", state: "failed", started_at: null, finished_at: null, duration_s: null, message: null },
      ],
      progress: null,
      result: null,
      copy: null,
      log_lines: 0,
      can_cancel: false,
      can_close: false,
    };
    mockApi({
      [`GET /operations/${OP}`]: { body: job },
      [`GET /operations/${OP}/logs`]: { body: { lines: [], last_seq: 0, finished: true } },
    });
    const { wrapper: w } = await mountApp(OperationView, { path: `/activity/${OP}` });
    useAuthStore().setUser(ADMIN);
    await flushPromises();
    const text = w.text();
    expect(text).toContain("Maintenance");
    expect(text).toContain("Cleanup");
    expect(text).toContain("Prune");
    expect(text).toContain("Integrity check");
    expect(text).toContain("central");
    expect(w.get('[data-testid="operation-reason"]').text()).toContain("Errors in the data");
    expect(text).not.toContain("maintenance.");
    expect(text).not.toContain("activity.");
    w.unmount();
  });
});
