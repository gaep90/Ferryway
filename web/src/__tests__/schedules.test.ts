import { flushPromises } from "@vue/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Candidate, ScheduleDetail, ScheduleRun, ScheduleRunDetail, ScheduleSettings, ScheduleSummary } from "@/api/schedules";
import StackSchedules from "@/components/schedules/StackSchedules.vue";
import { messages } from "@/i18n";
import { daysText, reasonText, SCHEDULE_REASONS } from "@/lib/schedules";
import { useAuthStore } from "@/stores/auth";
import ScheduleDetailView from "@/views/ScheduleDetailView.vue";
import ScheduleRunView from "@/views/ScheduleRunView.vue";
import SchedulesView from "@/views/SchedulesView.vue";
import { ADMIN, mockApi, mountApp, OBSERVER } from "./helpers";

const T0 = Date.parse("2027-01-11T10:00:00Z");
const SID = "0190a0b2-0000-7000-8000-00000000c001";
const RID = "0190a0b2-0000-7000-8000-00000000c101";
const STACK_A = "0190a0b2-0000-7000-8000-00000000a001";
const STACK_B = "0190a0b2-0000-7000-8000-00000000a002";
const STACK_C = "0190a0b2-0000-7000-8000-00000000a003";
const NODE = "0190a0b2-0000-7000-8000-00000000b001";
const NAS = "0190a0b2-0000-7000-8000-0000000000d1";

const SETTINGS: ScheduleSettings = { max_parallel_nodes: 2, queue_wait_minutes: 60, installation_time_zone: "Europe/Rome" };

const SUMMARY: ScheduleSummary = {
  id: SID,
  name: "nightly-example",
  enabled: true,
  time: "02:30",
  weekdays: [0, 1, 2, 3, 4],
  time_zone: "Europe/Rome",
  item_count: 2,
  next_run_at: "2027-01-12T01:30:00Z",
  next_run_local: "2027-01-12T02:30:00+01:00",
  last_run: { id: RID, status: "partial", trigger: "scheduled", planned_at: "2027-01-11T01:30:00Z", finished_at: "2027-01-11T01:50:00Z" },
  ping_success_set: true,
  ping_success_hint: "https://monitor.example.test",
  ping_failure_set: false,
  ping_failure_hint: null,
  created_at: "2027-01-01T00:00:00Z",
  updated_at: "2027-01-01T00:00:00Z",
};

const DETAIL: ScheduleDetail = {
  ...SUMMARY,
  items: [
    { position: 0, stack_id: STACK_A, stack_name: "app-example", stack_kind: "compose", stack_status: "present", node_id: NODE, node_name: "node-example" },
    { position: 1, stack_id: STACK_B, stack_name: "db-example", stack_kind: "compose", stack_status: "present", node_id: NODE, node_name: "node-example" },
  ],
  next_runs: [{ at: "2027-01-12T01:30:00Z", local: "2027-01-12T02:30:00+01:00", shifted: false, repeated: false }],
  warnings: [{ code: "same_time_overlap", stack_id: STACK_A, stack_name: "app-example", other_schedule_name: "other-example" }],
};

const CANDIDATES: Candidate[] = [
  { stack_id: STACK_A, stack_name: "app-example", node_id: NODE, node_name: "node-example", destination_id: null, destination_name: null, critical: null },
  { stack_id: STACK_B, stack_name: "db-example", node_id: NODE, node_name: "node-example", destination_id: NAS, destination_name: "nas-example", critical: null },
  { stack_id: STACK_C, stack_name: "web-example", node_id: NODE, node_name: "node-example", destination_id: null, destination_name: null, critical: "proxy" },
];
const DESTINATIONS = [{ id: NAS, name: "nas-example", kind: "local", enabled: true }];

function runOf(extra: Partial<ScheduleRun>): ScheduleRun {
  return {
    id: RID,
    schedule_id: SID,
    schedule_name: "nightly-example",
    trigger: "scheduled",
    planned_at: "2027-01-11T01:30:00Z",
    planned_local: "2027-01-11T02:30:00+01:00",
    time_zone: "Europe/Rome",
    started_at: "2027-01-11T01:30:05Z",
    finished_at: "2027-01-11T01:50:05Z",
    duration_s: 1200,
    status: "partial",
    reason: null,
    requested_by: "system",
    requested_by_name: null,
    succeeded: 1,
    failed: 1,
    skipped: 0,
    cancelled: 0,
    unknown: 0,
    ping_kind: "failure",
    ping_status: "failed",
    ping_error: "timeout",
    ping_attempts: 4,
    ping_at: "2027-01-11T01:52:00Z",
    cancel_requested_at: null,
    interrupted_at: null,
    ...extra,
  };
}

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval", "Date"], now: T0 });
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("rounds list", () => {
  it("shows time, days, zone, next run and last run, and runs a round after confirmation", async () => {
    const mock = mockApi({
      "GET /schedules": { body: [SUMMARY] },
      "GET /schedules/settings": { body: SETTINGS },
      [`POST /schedules/${SID}/run`]: { status: 202, body: { run_id: RID } },
      [`GET /schedule-runs/${RID}`]: { body: { ...runOf({ status: "running" }), lanes: [], items: [] } },
    });
    const { wrapper: w, router } = await mountApp(SchedulesView, { path: "/schedules" });
    useAuthStore().setUser(ADMIN);
    await flushPromises();
    expect(w.get('[data-testid="schedule-when"]').text()).toBe("02:30, Mon–Fri, Europe/Rome");
    expect(w.get('[data-testid="schedule-next"]').text()).toContain("2:30");
    expect(w.get('[data-testid="schedule-last"]').text()).toContain("Partly failed");
    expect(w.get('[data-testid="schedule-settings"]').text()).toContain("Europe/Rome");

    await w.get(`[data-testid="schedule-run-${SID}"]`).trigger("click");
    await flushPromises();
    expect(w.text()).toContain("The 2 stacks of this schedule are backed up now.");
    await w.get('[data-testid="schedule-run-confirm"]').trigger("click");
    await flushPromises();
    expect(mock.find("POST", `/schedules/${SID}/run`)).toHaveLength(1);
    expect(router.currentRoute.value.fullPath).toBe(`/schedule-runs/${RID}`);
  });

  it("polls in the background and hides admin actions from observers", async () => {
    const mock = mockApi({ "GET /schedules": { body: [SUMMARY] }, "GET /schedules/settings": { body: SETTINGS } });
    const { wrapper: w } = await mountApp(SchedulesView, { path: "/schedules", locale: "it" });
    useAuthStore().setUser(OBSERVER);
    await flushPromises();
    expect(w.find('[data-testid="schedule-add"]').exists()).toBe(false);
    expect(w.find(`[data-testid="schedule-run-${SID}"]`).exists()).toBe(false);
    expect(w.get('[data-testid="schedule-when"]').text()).toBe("02:30, lun–ven, Europe/Rome");
    await vi.advanceTimersByTimeAsync(5000);
    const calls = mock.find("GET", "/schedules");
    expect(calls.length).toBeGreaterThanOrEqual(2);
    expect(calls.at(-1)!.headers["x-ferryway-background"]).toBe("1");
  });

  it("validates and saves the settings", async () => {
    const mock = mockApi({
      "GET /schedules": { body: [] },
      "GET /schedules/settings": { body: SETTINGS },
      "PATCH /schedules/settings": { body: { ...SETTINGS, max_parallel_nodes: 1 } },
    });
    const { wrapper: w } = await mountApp(SchedulesView, { path: "/schedules" });
    useAuthStore().setUser(ADMIN);
    await flushPromises();
    expect(w.find('[data-testid="schedules-empty"]').exists()).toBe(true);
    expect(w.find('[data-illustration="no-schedules"]').exists()).toBe(true);
    await w.get('[data-testid="settings-nodes"] input, input[data-testid="settings-nodes"]').setValue("3");
    await w.get('[data-testid="settings-save"]').trigger("click");
    await flushPromises();
    expect(w.get('[data-testid="settings-message"]').text()).toContain("nodes 1 or 2");
    await w.get('input[data-testid="settings-nodes"], [data-testid="settings-nodes"] input').setValue("1");
    await w.get('[data-testid="settings-save"]').trigger("click");
    await flushPromises();
    expect(mock.find("PATCH", "/schedules/settings")[0]!.body).toEqual({ max_parallel_nodes: 1, queue_wait_minutes: 60 });
  });
});

describe("round editor", () => {
  it("creates a round: days shortcut, installation zone preset, stacks in order, preview notes, write-only ping", async () => {
    const mock = mockApi({
      "GET /schedules": { body: [] },
      "GET /schedules/settings": { body: SETTINGS },
      "GET /schedules/candidates": { body: CANDIDATES },
      "GET /destinations": { body: DESTINATIONS },
      "GET /schedules/preview": {
        body: [
          { at: "2027-03-28T01:00:00Z", local: "2027-03-28T03:00:00+02:00", shifted: true, repeated: false },
          { at: "2027-10-31T00:30:00Z", local: "2027-10-31T02:30:00+02:00", shifted: false, repeated: true },
        ],
      },
      "POST /schedules": { status: 201, body: { ...DETAIL, id: SID } },
      [`GET /schedules/${SID}`]: { body: DETAIL },
      [`GET /schedules/${SID}/runs`]: { body: [] },
    });
    const { wrapper: w, router } = await mountApp(SchedulesView, { path: "/schedules" });
    useAuthStore().setUser(ADMIN);
    await flushPromises();
    await w.get('[data-testid="schedule-add"]').trigger("click");
    await flushPromises();

    const zone = w.get('[data-testid="editor-zone"]').element as HTMLSelectElement;
    expect(zone.value).toBe("Europe/Rome");
    expect(zone.selectedOptions[0]!.textContent).toContain("installation time zone");
    await w.get('[data-testid="editor-work-days"]').trigger("click");
    expect((w.get('[data-testid="editor-day-5"]').element as HTMLInputElement).checked).toBe(false);

    const notes = w.findAll('[data-testid="editor-preview-note"]').map((n) => n.text());
    expect(notes[0]).toContain("02:30 does not exist on");
    expect(notes[0]).toContain("3:00");
    expect(notes[1]).toContain("runs once, at the first");
    const preview = mock.find("GET", "/schedules/preview").at(-1)!;
    expect(preview.query.getAll("weekdays")).toEqual(["0", "1", "2", "3", "4"]);

    await w.get('[data-testid="editor-name"] input, input[data-testid="editor-name"]').setValue("nightly-example");
    await w.get('[data-testid="scope-some"]').setValue(true);
    await w.get('[data-testid="scope-own"]').setValue(true);
    expect(w.get('[data-testid="scope-without"]').text()).toContain("app-example"); // said before saving
    for (const name of ["app-example", "db-example"]) {
      expect(w.get('[data-testid="editor-order"]').text()).toContain(name);
    }
    await w.get('[data-testid="editor-down-0"]').trigger("click");
    expect(w.get('[data-testid="editor-item-0"]').text()).toContain("db-example");
    await w
      .get('[data-testid="editor-ping-success-input"] input, input[data-testid="editor-ping-success-input"]')
      .setValue("https://monitor.example.test/api/push/abc");
    await w.get('[data-testid="schedule-editor"]').trigger("submit");
    await flushPromises();

    const body = mock.find("POST", "/schedules")[0]!.body as Record<string, unknown>;
    expect(body).toEqual({
      name: "nightly-example",
      time: "02:30",
      weekdays: [0, 1, 2, 3, 4],
      time_zone: "Europe/Rome",
      enabled: true,
      stack_ids: [STACK_B, STACK_A],
      node_id: null,
      destination_id: null,
      excluded_stack_ids: [],
      confirmed_stack_ids: [],
      ping_success_url: "https://monitor.example.test/api/push/abc",
      ping_failure_url: null,
    });
    expect(router.currentRoute.value.fullPath).toBe(`/schedules/${SID}`);
  });

  it("proposes the whole node, leaves the reverse proxy out until it is ticked", async () => {
    const mock = mockApi({
      "GET /schedules": { body: [] },
      "GET /schedules/settings": { body: SETTINGS },
      "GET /schedules/candidates": { body: CANDIDATES },
      "GET /destinations": { body: DESTINATIONS },
      "GET /schedules/preview": { body: [] },
      "POST /schedules": { status: 201, body: DETAIL },
      [`GET /schedules/${SID}`]: { body: DETAIL },
      [`GET /schedules/${SID}/runs`]: { body: [] },
    });
    const { wrapper: w } = await mountApp(SchedulesView, { path: "/schedules" });
    useAuthStore().setUser(ADMIN);
    await flushPromises();
    await w.get('[data-testid="schedule-add"]').trigger("click");
    await flushPromises();
    expect((w.get('[data-testid="scope-node"]').element as HTMLInputElement).checked).toBe(true);
    expect((w.get('[data-testid="scope-destination"]').element as HTMLSelectElement).value).toBe(NAS);
    expect(w.get('[data-testid="scope-excluded"]').text()).toContain("ports 80 or 443");
    await w.get('[data-testid="scope-include-app-example"]').setValue(false);
    await w.get('[data-testid="scope-include-web-example"]').setValue(true);
    await w.get('[data-testid="schedule-editor"]').trigger("submit");
    await flushPromises();
    expect(mock.find("POST", "/schedules")[0]!.body).toMatchObject({
      name: "node-example",
      stack_ids: [STACK_B, STACK_C],
      node_id: NODE,
      destination_id: NAS,
      excluded_stack_ids: [STACK_A],
      confirmed_stack_ids: [STACK_B, STACK_C],
    });
  });

  it("opens by itself when the overview's invitation leads here, once", async () => {
    mockApi({
      "GET /schedules": { body: [] },
      "GET /schedules/settings": { body: SETTINGS },
      "GET /schedules/candidates": { body: CANDIDATES },
      "GET /destinations": { body: DESTINATIONS },
      "GET /schedules/preview": { body: [] },
    });
    const pinia = await mountApp(SchedulesView, { path: "/schedules?new=1", user: ADMIN });
    await flushPromises();
    expect((pinia.wrapper.get('[data-testid="scope-node"]').element as HTMLInputElement).checked).toBe(true);
    expect(pinia.router.currentRoute.value.fullPath).toBe("/schedules");
  });

  it("edits a round: a stored ping URL is kept unless removed or replaced; errors show their text", async () => {
    const mock = mockApi({
      [`GET /schedules/${SID}`]: { body: DETAIL },
      [`GET /schedules/${SID}/runs`]: { body: [] },
      "GET /schedules/settings": { body: SETTINGS },
      "GET /schedules/candidates": { body: CANDIDATES },
      "GET /destinations": { body: DESTINATIONS },
      "GET /schedules/preview": { body: [] },
      [`PATCH /schedules/${SID}`]: [
        { status: 409, body: { detail: "taken", code: "name_taken" } },
        { body: { ...DETAIL, ping_success_set: false, ping_success_hint: null } },
      ],
    });
    const { wrapper: w } = await mountApp(ScheduleDetailView, { path: `/schedules/${SID}` });
    useAuthStore().setUser(ADMIN);
    await flushPromises();
    await w.get('[data-testid="detail-edit"]').trigger("click");
    await flushPromises();
    expect(w.get('[data-testid="editor-ping-success"]').text()).toContain("Set (https://monitor.example.test)");
    expect(w.get('[data-testid="editor-ping-success"]').text()).not.toContain("api/push");
    await w.get('input[data-testid="editor-name"], [data-testid="editor-name"] input').setValue("other-name");
    await w.get('[data-testid="schedule-editor"]').trigger("submit");
    await flushPromises();
    expect(w.get('[data-testid="editor-error"]').text()).toBe("Another schedule has this name.");
    expect(mock.find("PATCH", `/schedules/${SID}`)[0]!.body).toEqual({ name: "other-name" });

    await w.get('[data-testid="editor-ping-success-remove"]').trigger("click");
    await w.get('[data-testid="schedule-editor"]').trigger("submit");
    await flushPromises();
    expect(mock.find("PATCH", `/schedules/${SID}`)[1]!.body).toEqual({ name: "other-name", ping_success_url: null });
  });
});

describe("round page and runs", () => {
  it("shows warnings, history, the skipped text and the ping result", async () => {
    mockApi({
      [`GET /schedules/${SID}`]: { body: DETAIL },
      [`GET /schedules/${SID}/runs`]: {
        body: [
          runOf({}),
          runOf({
            id: "0190a0b2-0000-7000-8000-00000000c102",
            status: "skipped",
            reason: "central_off",
            started_at: null,
            finished_at: null,
            duration_s: null,
            ping_status: "none",
            ping_error: null,
          }),
          runOf({
            id: "0190a0b2-0000-7000-8000-00000000c103",
            trigger: "manual",
            requested_by_name: "admin-example",
            status: "succeeded",
            ping_status: "sent",
          }),
        ],
      },
      "GET /schedules/settings": { body: SETTINGS },
    });
    const { wrapper: w } = await mountApp(ScheduleDetailView, { path: `/schedules/${SID}` });
    useAuthStore().setUser(OBSERVER);
    await flushPromises();
    expect(w.get('[data-testid="detail-warnings"]').text()).toContain(
      "app-example is also in schedule other-example, which runs at the same time",
    );
    expect(w.get('[data-testid="run-skipped-text"]').text()).toMatch(
      /The central was off at 2:30\s?AM; this run was not started and will not be recovered\./,
    );
    const pings = w.findAll('[data-testid="run-ping"]').map((p) => p.text());
    expect(pings).toEqual(["Failed: no answer in time", "Not configured", "Sent"]);
    expect(w.text()).toContain("Run by hand by admin-example");
    expect(w.find('[data-testid="detail-edit"]').exists()).toBe(false);
  });

  it("run detail: lanes, reasons, incomplete copy, back up now and cancel", async () => {
    const detail: ScheduleRunDetail = {
      ...runOf({ status: "running", finished_at: null, duration_s: null, ping_status: "none" }),
      lanes: [{ id: "l1", node_id: NODE, node_name: "node-example", position: 0, state: "active", started_at: null, finished_at: null }],
      items: [
        { id: "i1", lane_id: "l1", position: 0, stack_id: STACK_A, stack_name: "app-example", state: "succeeded", reason: null, operation_id: "op-1", first_operation_id: "op-0", handed_over_at: null, started_at: null, finished_at: null, duration_s: 75, downtime_s: 42, complete: false, late: false },
        { id: "i2", lane_id: "l1", position: 1, stack_id: STACK_B, stack_name: "db-example", state: "skipped", reason: "stack_busy", operation_id: null, first_operation_id: null, handed_over_at: null, started_at: null, finished_at: null, duration_s: null, downtime_s: null, complete: null, late: false },
        { id: "i3", lane_id: "l1", position: 2, stack_id: STACK_A, stack_name: "tool-example", state: "succeeded", reason: null, operation_id: "op-3", first_operation_id: null, handed_over_at: null, started_at: null, finished_at: null, duration_s: 5, downtime_s: null, complete: null, late: false },
      ],
    };
    const mock = mockApi({
      [`GET /schedule-runs/${RID}`]: { body: detail },
      [`POST /stacks/${STACK_B}/backup`]: { status: 202, body: { operation_id: "op-9", queued: false } },
      [`POST /schedule-runs/${RID}/cancel`]: { status: 202, body: { id: RID } },
    });
    const { wrapper: w } = await mountApp(ScheduleRunView, { path: `/schedule-runs/${RID}` });
    useAuthStore().setUser(ADMIN);
    await flushPromises();
    expect(w.get('[data-testid="run-lanes-list"]').text()).toContain("node-example");
    expect(w.get('[data-testid="item-incomplete"]').text()).toBe("Incomplete");
    expect(w.get('[data-testid="run-item-2"] [data-testid="item-no-copy"]').text()).toBe("No copy recorded");
    expect(w.findAll('[data-testid="item-no-copy"]')).toHaveLength(1);
    expect(w.get('[data-testid="run-item-0"]').text()).toContain("1 min 15 s");
    expect(w.get('[data-testid="run-item-0"]').text()).toContain("42 s");
    expect(w.get('[data-testid="run-item-0"]').text()).toContain("Retried once after a stale lock");
    expect(w.get('[data-testid="run-item-1"] [data-testid="item-reason"]').text()).toBe(
      "The previous backup of this stack was still queued or running. Run it now if needed.",
    );
    // A copy that is incomplete or missing makes the item failed, as the round counts it
    // (owner decision of 11 Dec): the failed look, the cause as the reason, and a new backup.
    for (const pos of [0, 2]) {
      expect(w.get(`[data-testid="run-item-${pos}"] [data-testid="item-state"]`).text()).toBe("Failed");
      expect(w.find(`[data-testid="item-backup-${pos}"]`).exists()).toBe(true);
    }
    expect(w.get('[data-testid="run-item-0"] [data-testid="item-reason"]').text()).toContain("some files could not be read");
    expect(w.get('[data-testid="run-item-2"] [data-testid="item-reason"]').text()).toContain("without recording a copy");
    expect(w.text()).not.toContain("Succeeded");
    await w.get('[data-testid="item-backup-1"]').trigger("click");
    await flushPromises();
    expect(mock.find("POST", `/stacks/${STACK_B}/backup`)).toHaveLength(1);
    expect(w.get('[data-testid="run-notice"]').text()).toContain("Backup of db-example started.");
    await w.get('[data-testid="run-cancel"]').trigger("click");
    await flushPromises();
    await w.get('[data-testid="run-cancel-confirm"]').trigger("click");
    await flushPromises();
    expect(mock.find("POST", `/schedule-runs/${RID}/cancel`)).toHaveLength(1);
  });

  it("stack page section lists the rounds of a stack", async () => {
    mockApi({
      [`GET /stacks/${STACK_A}/schedules`]: {
        body: [{ id: SID, name: "nightly-example", enabled: true, time: "02:30", weekdays: [0, 1, 2, 3, 4, 5, 6], time_zone: "Europe/Rome", position: 0, next_run_at: "2027-01-12T01:30:00Z", next_run_local: null }],
      },
      [`GET /stacks/${STACK_B}/schedules`]: { body: [] },
    });
    const { wrapper: w } = await mountApp({
      components: { StackSchedules },
      template: `<div><StackSchedules stack-id="${STACK_A}" /><StackSchedules stack-id="${STACK_B}" /></div>`,
    });
    await flushPromises();
    expect(w.get(`[data-testid="stack-schedule-${SID}"]`).text()).toContain("02:30, every day, Europe/Rome, position 1");
    expect(w.find('[data-testid="stack-schedules-empty"]').exists()).toBe(true);
  });
});

describe("refused actions", () => {
  it("shows why a round was not deleted, with the dialog closed", async () => {
    mockApi({
      [`GET /schedules/${SID}`]: { body: DETAIL },
      [`GET /schedules/${SID}/runs`]: { body: [] },
      [`DELETE /schedules/${SID}`]: { status: 409, body: { code: "conflict" } },
    });
    const { wrapper: w } = await mountApp(ScheduleDetailView, { path: `/schedules/${SID}` });
    useAuthStore().setUser(ADMIN);
    await flushPromises();
    await w.get('[data-testid="detail-delete"]').trigger("click");
    await w.get('[data-testid="delete-name"]').setValue(DETAIL.name);
    w.get('[data-testid="delete-confirm"]').element.closest("form")!.dispatchEvent(new Event("submit"));
    await flushPromises();
    expect(w.find('[data-testid="detail-error"]').exists()).toBe(true);
    expect(w.find('[data-testid="delete-confirm"]').exists()).toBe(false);
    w.unmount();
  });

  it("shows why a run was not cancelled, with the dialog closed", async () => {
    mockApi({
      [`GET /schedule-runs/${RID}`]: { body: { ...runOf({ status: "running", finished_at: null, duration_s: null }), lanes: [], items: [] } },
      [`POST /schedule-runs/${RID}/cancel`]: { status: 409, body: { code: "finished" } },
    });
    const { wrapper: w } = await mountApp(ScheduleRunView, { path: `/schedule-runs/${RID}` });
    useAuthStore().setUser(ADMIN);
    await flushPromises();
    await w.get('[data-testid="run-cancel"]').trigger("click");
    await w.get('[data-testid="run-cancel-confirm"]').trigger("click");
    await flushPromises();
    expect(w.find('[data-testid="run-error"]').exists()).toBe(true);
    expect(w.find('[data-testid="run-cancel-confirm"]').exists()).toBe(false);
    w.unmount();
  });
});

describe("texts", () => {
  it("every reason code has an English and an Italian text that says what happened", () => {
    for (const locale of ["en", "it"] as const) {
      const reasons = (messages[locale] as unknown as { schedules: { reasons: Record<string, string> } }).schedules.reasons;
      for (const code of SCHEDULE_REASONS) expect(reasons[code], `${locale} ${code}`).toMatch(/\w{3}/);
    }
    const t = (key: string) => key;
    expect(reasonText(t, "stack_busy")).toBe("schedules.reasons.stack_busy");
    expect(reasonText(t, "downtime_limit")).toBe("activity.reasons.downtime_limit");
    expect(reasonText(t, "something_new")).toBe("something_new");
  });

  it("writes day ranges in the user's language, Monday first", () => {
    const t = (key: string) => (key === "schedules.everyDay" ? "every day" : key);
    expect(daysText(t, [0, 1, 2, 3, 4], "en")).toBe("Mon–Fri");
    expect(daysText(t, [6, 0, 2], "en")).toBe("Mon, Wed, Sun");
    expect(daysText(t, [0, 1, 2, 3, 4, 5, 6], "en")).toBe("every day");
    expect(daysText(t, [5, 6], "it")).toBe("sab, dom");
  });
});
