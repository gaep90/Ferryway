import { flushPromises } from "@vue/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Overview, StackRow } from "@/api/overview";
import type { OverviewPrefs } from "@/api/types";
import { formatDayTime } from "@/lib/format";
import { dayCells, initialPrefs, lastDays } from "@/lib/overview";
import { useAuthStore } from "@/stores/auth";
import OverviewSettingsView from "@/views/OverviewSettingsView.vue";
import OverviewView from "@/views/OverviewView.vue";
import { ADMIN, mockApi, mountApp } from "./helpers";

const T0 = Date.parse("2027-01-13T10:00:00Z");
const RUN = "0190a0b2-0000-7000-8000-00000000c101";
const ROUND = "0190a0b2-0000-7000-8000-00000000c001";
const NODE_A = "0190a0b2-0000-7000-8000-00000000b001";
const NODE_B = "0190a0b2-0000-7000-8000-00000000b002";
const STACK_A = "0190a0b2-0000-7000-8000-00000000a001";
const STACK_B = "0190a0b2-0000-7000-8000-00000000a002";
const STACK_C = "0190a0b2-0000-7000-8000-00000000a003";
const DEST_A = "0190a0b2-0000-7000-8000-00000000d001";
const DEST_B = "0190a0b2-0000-7000-8000-00000000d002";
const OP = "0190a0b2-0000-7000-8000-00000000e001";

const row = (part: Partial<StackRow>): StackRow => ({
  id: STACK_A,
  name: "app-example",
  node_id: NODE_A,
  node: "node-example",
  kind: "compose",
  health: "healthy",
  scheduled: true,
  without_recent_copy: false,
  last_complete_copy_at: "2027-01-13T01:35:00Z",
  last_planned_run_at: "2027-01-13T01:30:00Z",
  last_copy_bytes: 7_000_000_000,
  next_run_at: "2027-01-14T01:30:00Z",
  history: [],
  ...part,
});

const FINE: Overview = {
  generated_at: "2027-01-13T10:00:00Z",
  last_round: null,
  next_rounds: [],
  stacks_total: 1,
  stacks: [row({})],
  stacks_without_recent_copy: [],
  stacks_unscheduled: [],
  nodes_total: 1,
  nodes_unreachable: [],
  destinations: [],
  alerts: { open: 0, open_by_severity: { critical: 0, high: 0, medium: 0, low: 0, info: 0 } },
  maintenance: { to_verify: 0, not_checked_14d: 0, prune_failed: 0, unknown_copies: 0 },
};

const BUSY: Overview = {
  ...FINE,
  last_round: {
    id: RUN,
    schedule_id: ROUND,
    schedule_deleted: false,
    name: "main-example",
    status: "partial",
    reason: null,
    trigger: "scheduled",
    planned_at: "2027-01-13T01:30:00Z",
    started_at: "2027-01-13T01:30:05Z",
    finished_at: "2027-01-13T01:50:00Z",
    succeeded: 3,
    failed: 1,
    skipped: 0,
    cancelled: 0,
    unknown: 0,
  },
  next_rounds: [{ id: ROUND, name: "main-example", at: "2027-01-14T01:30:00Z", stacks: 2 }],
  stacks_total: 3,
  stacks: [
    row({
      health: "unhealthy",
      history: [
        { at: "2027-01-11T12:00:00Z", outcome: "skipped", round: "main-example", reason: "central_off", operation_id: null },
        { at: "2027-01-12T12:00:00Z", outcome: "failed", round: "main-example", reason: null, operation_id: OP },
        { at: "2027-01-12T11:00:00Z", outcome: "succeeded", round: null, reason: null, operation_id: OP },
      ],
    }),
    row({ id: STACK_B, name: "db-example", without_recent_copy: true, last_complete_copy_at: null, last_copy_bytes: null }),
    row({ id: STACK_C, name: "web-example", node_id: NODE_B, node: "node-other", kind: "container", scheduled: false, next_run_at: null }),
  ],
  nodes_total: 2,
  nodes_unreachable: [{ id: NODE_B, name: "node-other", since: "2027-01-13T08:00:00Z" }],
  destinations: [
    { id: DEST_A, name: "local-example", kind: "local", enabled: true, status: "ok", used_bytes: 5_000_000_000, free_bytes: 15_000_000_000, total_bytes: 20_000_000_000, space_at: "2027-01-13T09:00:00Z" },
    { id: DEST_B, name: "s3-example", kind: "s3", enabled: false, status: "disabled", used_bytes: null, free_bytes: null, total_bytes: null, space_at: null },
  ],
  alerts: { open: 3, open_by_severity: { critical: 1, high: 2, medium: 0, low: 0, info: 0 } },
  maintenance: { to_verify: 1, not_checked_14d: 0, prune_failed: 2, unknown_copies: 0 },
};

const id = (name: string) => `[data-testid="${name}"]`;

/** The page as a signed-in user with these choices sees it. */
async function page(data: Overview, prefs: Partial<OverviewPrefs> = {}, locale: "en" | "it" = "en") {
  const api = mockApi({ "GET /overview": { body: data } });
  const { wrapper } = await mountApp(OverviewView, { locale });
  useAuthStore().setUser({ ...ADMIN, overview: { ...initialPrefs(), ...prefs } });
  await flushPromises();
  return { wrapper, api };
}

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval", "Date"], now: T0 });
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

describe("the rules", () => {
  it("cuts days in the browser's time zone and shows the last outcome", () => {
    const days = lastDays(T0, 7);
    expect(days).toHaveLength(7);
    const local = (daysAgo: number, hour: number) => {
      const now = new Date(T0);
      return new Date(now.getFullYear(), now.getMonth(), now.getDate() - daysAgo, hour).toISOString();
    };
    const event = (at: string, outcome: StackRow["history"][number]["outcome"]) => ({ at, outcome, round: null, reason: null, operation_id: null });
    const cells = dayCells(
      { history: [event(local(3, 2), "succeeded"), event(local(3, 1), "failed"), event(local(2, 0), "succeeded"), event(local(2, 23), "succeeded"), event(local(1, 1), "succeeded"), event(local(1, 2), "skipped"), event(local(0, 1), "skipped"), event(local(0, 2), "incomplete")] },
      days,
    );
    expect(cells.map((c) => c.state)).toEqual(["none", "none", "none", "ok", "ok", "skipped", "failed"]);
    expect(cells[4]!.copies).toBe(2);
  });

  it("names the near days and dates the others", () => {
    const at = (offset: number) => new Date(T0 + offset * 86_400_000).toISOString();
    expect(formatDayTime(at(0), T0, "en")).toMatch(/^today, /);
    expect(formatDayTime(at(1), T0, "it")).toMatch(/^domani, /);
    expect(formatDayTime(at(-1), T0, "en")).toMatch(/^yesterday, /);
    expect(formatDayTime(at(-4), T0, "en")).toMatch(/^Jan 9, /);
    expect(formatDayTime(at(-30), T0, "en")).toMatch(/2026/);
  });
});

describe("OverviewView", () => {
  it("opens with how many stacks have a recent copy, which do not, and the next round", async () => {
    const { wrapper } = await page(BUSY);
    expect(wrapper.get("h1").text()).toBe("1 of the 2 stacks in a schedule has a recent copy");
    const lead = wrapper.get(id("overview-lead")).text();
    expect(lead).toContain("Without a recent copy: db-example.");
    expect(lead).toContain("Stacks without an enabled schedule: 1.");
    expect(lead).toContain("Next run: main-example, tomorrow");
    wrapper.unmount();
  });

  it("lists what needs attention, each with its page", async () => {
    const { wrapper } = await page(BUSY);
    const fix = (name: string) => wrapper.get(id(`overview-fix-${name}`));
    expect(fix(`node-${NODE_B}`).text()).toContain("node-other does not answer");
    expect(fix(`node-${NODE_B}`).text()).toContain("Last heard from 2 hours ago");
    expect(fix(`health-${STACK_A}`).get("a").attributes("href")).toBe(`/stacks/${STACK_A}`);
    expect(fix(`copy-${STACK_B}`).text()).toContain("No copy yet");
    expect(fix("round").text()).toContain("Succeeded: 3 · Failed: 1 · Skipped: 0");
    expect(fix("round").get("a").attributes("href")).toBe(`/schedule-runs/${RUN}`);
    expect(fix("alerts").text()).toContain("Critical: 1 · High: 2");
    expect(fix("maintenance").text()).toContain("Repositories to verify: 1 · Repositories whose last prune failed: 2");
    wrapper.unmount();
  });

  it("has no attention section when nothing is wrong", async () => {
    const { wrapper } = await page(FINE);
    expect(wrapper.get("h1").text()).toBe("Every stack in a schedule has a recent copy");
    expect(wrapper.find(id("overview-fix")).exists()).toBe(false);
    expect(wrapper.get(id("overview-maintenance-fine")).text()).toContain("Checks are recent");
    expect(wrapper.get(id("overview-round-none")).text()).toBe("No schedule has run yet.");
    wrapper.unmount();
  });

  it("shows the table by default: columns, health, next copy, a stack in no round", async () => {
    const { wrapper } = await page(BUSY);
    const table = wrapper.get(id("overview-table"));
    expect(table.findAll("thead th").map((h) => h.text())).toEqual(["Stack", "Type", "Health", "Last copy", "Last 14 days", "Next copy"]);
    const a = wrapper.get(id(`overview-stack-${STACK_A}`));
    expect(a.text()).toContain("Unhealthy");
    expect(a.get('[role="img"]').attributes("aria-label")).toBe("Last 14 days: 0 with a copy, 1 with a skipped copy, 1 with a failed copy");
    const c = wrapper.get(id(`overview-stack-${STACK_C}`)).text();
    expect(c).toContain("Not scheduled");
    expect(c).toContain("Unknown"); // its node is silent: the last health is not today's
    expect(c).not.toContain("Healthy");
    expect(table.text()).toContain("does not answer");
    wrapper.unmount();
  });

  it("follows the user's columns and puts the problems first", async () => {
    const stacks = [row({ id: STACK_C, name: "calm-example" }), row({ name: "ill-example", health: "unhealthy" })];
    const { wrapper } = await page({ ...FINE, stacks }, { columns: ["size"], grouping: "problems" });
    const table = wrapper.get(id("overview-table"));
    expect(table.findAll("thead th").map((h) => h.text())).toEqual(["Stack", "Size"]);
    expect(table.findAll("tbody a").map((a) => a.text())).toEqual(["ill-example", "calm-example"]);
    expect(table.text()).toContain("7 GB");
    wrapper.unmount();
  });

  it("shows the calendar and opens a day", async () => {
    const { wrapper } = await page(BUSY, { view: "calendar", days: 7 });
    expect(wrapper.find(id("overview-table")).exists()).toBe(false);
    const cell = wrapper.get(id(`overview-cell-${STACK_A}-2027-01-12`));
    expect(cell.attributes("data-state")).toBe("failed");
    expect(cell.attributes("aria-label")).toContain("Copy failed or incomplete");
    expect(cell.attributes("aria-expanded")).toBe("false");
    await cell.trigger("click");
    expect(cell.attributes("aria-expanded")).toBe("true");
    const detail = wrapper.get(id("overview-cell-detail"));
    expect(detail.text()).toMatch(/main-example, .*: failed/);
    expect(detail.text()).toMatch(/By hand, .*: succeeded/);
    expect(detail.get("a").attributes("href")).toBe(`/activity/${OP}`);
    await wrapper.get(id(`overview-cell-${STACK_A}-2027-01-11`)).trigger("click");
    expect(wrapper.get(id("overview-cell-detail")).text()).toContain("The central was off at its scheduled time.");
    await wrapper.get(id(`overview-cell-${STACK_A}-2027-01-11`)).trigger("click");
    expect(wrapper.find(id("overview-cell-detail")).exists()).toBe(false);
    wrapper.unmount();
  });

  it("shows the docks: stacks on their node, problems in words", async () => {
    const { wrapper } = await page(BUSY, { view: "docks" });
    const docks = wrapper.get(id("overview-docks"));
    expect(docks.text()).toContain("node-example");
    expect(wrapper.get(id(`overview-box-${STACK_A}`)).text()).toContain("Unhealthy");
    expect(wrapper.get(id(`overview-box-${STACK_B}`)).text()).toContain("No copy yet");
    expect(wrapper.get(id(`overview-box-${STACK_C}`)).text()).toContain("Not scheduled");
    expect(docks.text()).toContain("does not answer");
    wrapper.unmount();
  });

  it("orders and hides the sections, never the stacks", async () => {
    const { wrapper } = await page(BUSY, {
      sections: ["destinations", "stacks", "fix", "rounds", "repositories"],
      hidden: ["fix", "repositories"],
    });
    const shown = wrapper.findAll("section[data-testid]").map((s) => s.attributes("data-testid"));
    expect(shown).toEqual(["overview-destinations", "overview-stacks", "overview-rounds"]);
    expect(wrapper.get(id(`overview-space-${DEST_A}`)).text()).toBe("5 GB used, 15 GB free");
    expect(wrapper.get(id(`overview-space-${DEST_B}`)).text()).toBe("Space not reported");
    expect(wrapper.get(id("overview-destinations")).text()).toContain("Disabled");
    wrapper.unmount();
  });

  it("shows a skipped last round with its reason, and a deleted round without a link", async () => {
    const { wrapper } = await page({
      ...BUSY,
      last_round: { ...BUSY.last_round!, schedule_deleted: true, status: "skipped", reason: "central_off", started_at: null, succeeded: 0, failed: 0 },
    });
    const round = wrapper.get(id("overview-round")).text();
    expect(round).toContain("not run");
    expect(round).toContain("The central was off at its scheduled time.");
    expect(wrapper.find(id("overview-round-counts")).exists()).toBe(false);
    expect(wrapper.get(id("overview-round-status")).text()).toBe("Skipped");
    expect(wrapper.get(id("overview-round-name")).element.tagName).toBe("SPAN");
    expect(wrapper.get(id("overview-round-deleted")).text()).toBe("Schedule deleted");
    expect(wrapper.get(id("overview-round-link")).attributes("href")).toBe(`/schedule-runs/${RUN}`);
    wrapper.unmount();
  });

  it("before anything is added: says where nodes and stacks come from", async () => {
    const { wrapper } = await page({ ...FINE, stacks: [], stacks_total: 0, nodes_total: 0 });
    expect(wrapper.get("h1").text()).toBe("No stacks yet");
    expect(wrapper.get(id("overview-stacks")).text()).toContain("No nodes yet.");
    wrapper.unmount();
    const { wrapper: second } = await page({ ...FINE, stacks: [], stacks_total: 0 });
    expect(second.get(id("overview-stacks")).text()).toContain("No stacks yet.");
    second.unmount();
  });

  it("polls every 30 seconds in the background", async () => {
    const api = mockApi({ "GET /overview": [{ body: FINE }, { body: BUSY }] });
    const { wrapper } = await mountApp(OverviewView);
    expect(api.find("GET", "/overview")).toHaveLength(1);
    expect(api.calls[0]?.headers["x-ferryway-background"]).toBeUndefined();
    await vi.advanceTimersByTimeAsync(29_000);
    expect(api.find("GET", "/overview")).toHaveLength(1);
    await vi.advanceTimersByTimeAsync(1_000);
    await flushPromises();
    const calls = api.find("GET", "/overview");
    expect(calls).toHaveLength(2);
    expect(calls[1]?.headers["x-ferryway-background"]).toBe("1");
    expect(wrapper.text()).toContain("main-example");
    wrapper.unmount();
  });

  it("explains a failed load and retries", async () => {
    const api = mockApi({ "GET /overview": [{ status: 500, body: { code: "internal" } }, { body: FINE }] });
    const { wrapper } = await mountApp(OverviewView);
    const error = wrapper.get(id("overview-error"));
    expect(error.attributes("role")).toBe("alert");
    await error.get("button").trigger("click");
    await flushPromises();
    expect(api.find("GET", "/overview")).toHaveLength(2);
    expect(wrapper.find(id("overview-error")).exists()).toBe(false);
    expect(wrapper.find(id("overview-table")).exists()).toBe(true);
    wrapper.unmount();
  });

  it("renders in Italian", async () => {
    const { wrapper } = await page(BUSY, {}, "it");
    expect(wrapper.get("h1").text()).toBe("1 stack pianificato su 2 ha una copia recente");
    const text = wrapper.text();
    expect(text).toContain("Da sistemare");
    expect(text).toContain("node-other non risponde");
    expect(text).toContain("Non pianificata");
    expect(wrapper.get(id(`overview-space-${DEST_A}`)).text()).toBe("5 GB usati, 15 GB liberi");
    wrapper.unmount();
  });
});

describe("OverviewSettingsView", () => {
  async function settings(patch: Parameters<typeof mockApi>[0][string] = { body: undefined, status: 200 }) {
    const api = mockApi({ "GET /overview": { body: BUSY }, "PATCH /auth/me": patch, "GET /auth/me": { body: ADMIN } });
    const { wrapper } = await mountApp(OverviewSettingsView, { path: "/account/overview" });
    const auth = useAuthStore();
    auth.setUser({ ...ADMIN, overview: initialPrefs() });
    await flushPromises();
    const sent = () => api.find("PATCH", "/auth/me").map((c) => (c.body as { overview: OverviewPrefs }).overview);
    return { wrapper, auth, sent };
  }

  it("saves the view on the account at once and shows its options", async () => {
    const { wrapper, auth, sent } = await settings();
    expect(wrapper.find(id("overview-column-size")).exists()).toBe(true);
    await wrapper.get(id("overview-view-calendar")).setValue(true);
    await flushPromises();
    expect(sent()).toEqual([{ ...initialPrefs(), view: "calendar" }]);
    expect(auth.overview.view).toBe("calendar");
    expect(wrapper.find(id("overview-column-size")).exists()).toBe(false);
    expect(wrapper.find(id("overview-days-28")).exists()).toBe(true);
    expect(wrapper.get(id("overview-settings-status")).text()).toBe("Saved.");
    expect(wrapper.get(id("overview-preview")).find(id("overview-calendar")).exists()).toBe(true);
    wrapper.unmount();
  });

  it("keeps the columns in the table's order, moves and hides sections", async () => {
    const { wrapper, sent } = await settings();
    await wrapper.get(id("overview-column-kind")).setValue(false);
    await wrapper.get(id("overview-column-size")).setValue(true);
    await wrapper.get(id("overview-column-kind")).setValue(true);
    await flushPromises();
    expect(sent().at(-1)!.columns).toEqual(["kind", "health", "last", "days", "next", "size"]);
    const stacks = wrapper.get(id("overview-section-stacks"));
    expect(stacks.get("input").attributes("disabled")).toBeDefined();
    const up = stacks.findAll("button")[0]!;
    expect(up.attributes("aria-label")).toBe("Move up: Stacks");
    (up.element as HTMLElement).focus();
    await up.trigger("click");
    await flushPromises();
    expect(sent().at(-1)!.sections.slice(0, 2)).toEqual(["stacks", "fix"]);
    // First now: "up" is off, the focus is on "down" of the same row.
    expect(document.activeElement?.id).toBe("move-stacks-1");
    await wrapper.get(id("overview-section-repositories")).get("input").setValue(false);
    await flushPromises();
    expect(sent().at(-1)!.hidden).toEqual(["repositories"]);
    wrapper.unmount();
  });

  it("puts the initial values back, and undoes it", async () => {
    const { wrapper, auth } = await settings();
    await wrapper.get(id("overview-view-docks")).setValue(true);
    await flushPromises();
    await wrapper.get(id("overview-reset")).trigger("click");
    await flushPromises();
    expect(auth.overview).toEqual(initialPrefs());
    await wrapper.get(id("overview-undo")).trigger("click");
    await flushPromises();
    expect(auth.overview.view).toBe("docks");
    wrapper.unmount();
  });

  it("says when a change was not saved and shows the saved choice again", async () => {
    const { wrapper, auth } = await settings({ status: 500, body: { code: "internal" } });
    await wrapper.get(id("overview-view-docks")).setValue(true);
    await flushPromises();
    expect(wrapper.text()).toContain("The change was not saved");
    expect(auth.overview.view).toBe("table");
    expect((wrapper.get(id("overview-view-table")).element as HTMLInputElement).checked).toBe(true);
    wrapper.unmount();
  });
});

describe("a new installation", () => {
  it("invites to schedule the backups and opens the editor", async () => {
    mockApi({ "GET /overview": { body: { ...FINE, stacks: [row({ scheduled: false, next_run_at: null, last_complete_copy_at: null })] } } });
    const { wrapper, router } = await mountApp(OverviewView, { path: "/" });
    useAuthStore().setUser(ADMIN);
    await flushPromises();
    expect(wrapper.find(id("overview-lead")).exists()).toBe(false); // the invitation says it
    await wrapper.get(id("overview-schedule")).trigger("click");
    await flushPromises();
    expect(router.currentRoute.value.fullPath).toBe("/schedules?new=1");
    wrapper.unmount();
  });
});
