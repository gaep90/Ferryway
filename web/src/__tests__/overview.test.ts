import { flushPromises } from "@vue/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Overview } from "@/api/overview";
import OverviewView from "@/views/OverviewView.vue";
import { mockApi, mountApp } from "./helpers";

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

const FINE: Overview = {
  generated_at: "2027-01-13T10:00:00Z",
  last_round: null,
  stacks_total: 2,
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
    name: "nightly-example",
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
  stacks_total: 3,
  stacks_without_recent_copy: [
    { id: STACK_A, name: "app-example", node_id: NODE_A, node: "node-example", last_complete_copy_at: "2027-01-10T01:35:00Z", last_planned_run_at: "2027-01-13T01:30:00Z" },
    { id: STACK_B, name: "db-example", node_id: NODE_A, node: "node-example", last_complete_copy_at: null, last_planned_run_at: null },
  ],
  stacks_unscheduled: [
    { id: STACK_C, name: "web-example", node_id: NODE_B, node: "node-other", last_complete_copy_at: null, last_planned_run_at: null },
  ],
  nodes_total: 2,
  nodes_unreachable: [
    { id: NODE_A, name: "node-example", since: "2027-01-13T08:00:00Z" },
    { id: NODE_B, name: "node-other", since: null },
  ],
  destinations: [
    { id: DEST_A, name: "local-example", kind: "local", enabled: true, status: "ok", used_bytes: 5_000_000_000, free_bytes: 15_000_000_000, total_bytes: 20_000_000_000, space_at: "2027-01-13T09:00:00Z" },
    { id: DEST_B, name: "s3-example", kind: "s3", enabled: false, status: "disabled", used_bytes: null, free_bytes: null, total_bytes: null, space_at: null },
  ],
  alerts: { open: 3, open_by_severity: { critical: 1, high: 2, medium: 0, low: 0, info: 0 } },
  maintenance: { to_verify: 1, not_checked_14d: 0, prune_failed: 2, unknown_copies: 0 },
};

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval", "Date"], now: T0 });
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("OverviewView", () => {
  it("shows every card with what needs attention, with links", async () => {
    mockApi({ "GET /overview": { body: BUSY } });
    const { wrapper } = await mountApp(OverviewView);

    const round = wrapper.get('[data-testid="overview-round"]');
    expect(round.text()).toContain("nightly-example");
    expect(wrapper.get('[data-testid="overview-round-status"]').text()).toBe("Partly failed");
    expect(wrapper.get('[data-testid="overview-round-counts"]').text()).toBe("Succeeded: 3 · Failed: 1 · Skipped: 0");
    expect(wrapper.get('[data-testid="overview-round-link"]').attributes("href")).toBe(`/schedule-runs/${RUN}`);
    expect(wrapper.get('[data-testid="overview-round-name"]').attributes("href")).toBe(`/schedules/${ROUND}`);

    const nodes = wrapper.get('[data-testid="overview-nodes"]').text();
    expect(nodes).toContain("node-example");
    expect(nodes).toContain("Last heard from 2 hours ago");
    expect(nodes).toContain("node-other");
    expect(nodes).toContain("Never connected");

    expect(wrapper.get('[data-testid="overview-alerts-total"]').text()).toBe("Open alerts: 3");
    expect(wrapper.get('[data-testid="overview-severity-critical"]').text()).toBe("Critical: 1");
    expect(wrapper.get('[data-testid="overview-severity-high"]').text()).toBe("High: 2");
    expect(wrapper.find('[data-testid="overview-severity-medium"]').exists()).toBe(false);

    expect(wrapper.get(`[data-testid="overview-space-${DEST_A}"]`).text()).toBe("5 GB used, 15 GB free");
    expect(wrapper.get(`[data-testid="overview-space-${DEST_B}"]`).text()).toBe("Space not reported");
    expect(wrapper.get('[data-testid="overview-destinations"]').text()).toContain("Disabled");

    expect(wrapper.get('[data-testid="overview-maintenance-toVerify"]').text()).toBe("Repositories to verify: 1");
    expect(wrapper.get('[data-testid="overview-maintenance-pruneFailed"]').text()).toBe("Repositories whose last prune failed: 2");
    expect(wrapper.find('[data-testid="overview-maintenance-notChecked"]').exists()).toBe(false);

    const stacks = wrapper.get('[data-testid="overview-stacks-list"]');
    expect(stacks.text()).toContain("app-example");
    expect(stacks.text()).toContain("Last complete copy");
    expect(stacks.text()).toContain("No copy yet");
    expect(stacks.get("a").attributes("href")).toBe(`/stacks/${STACK_A}`);
    const unscheduled = wrapper.get('[data-testid="overview-unscheduled"]');
    expect(unscheduled.element.tagName).toBe("DETAILS");
    expect(unscheduled.attributes("open")).toBeUndefined(); // collapsed
    expect(unscheduled.text()).toContain("Stacks in no enabled round (1)");
    expect(unscheduled.text()).toContain("web-example");

    expect(wrapper.findAll('[data-testid="overview-fine"]')).toHaveLength(0);
    wrapper.unmount();
  });

  it("shows a skipped last round with its reason, and a deleted round without a link", async () => {
    const skipped: Overview = {
      ...BUSY,
      last_round: {
        ...BUSY.last_round!,
        schedule_deleted: true,
        status: "skipped",
        reason: "central_off",
        started_at: null,
        finished_at: "2027-01-13T09:00:00Z",
        succeeded: 0,
        failed: 0,
      },
    };
    mockApi({ "GET /overview": { body: skipped } });
    const { wrapper } = await mountApp(OverviewView);
    const round = wrapper.get('[data-testid="overview-round"]').text();
    expect(round).toContain("Planned for");
    expect(round).toContain("not run");
    expect(round).toContain("The central was off at the round time.");
    expect(wrapper.find('[data-testid="overview-round-counts"]').exists()).toBe(false);
    expect(wrapper.get('[data-testid="overview-round-status"]').text()).toBe("Skipped");
    const name = wrapper.get('[data-testid="overview-round-name"]');
    expect(name.element.tagName).toBe("SPAN");
    expect(name.text()).toBe("nightly-example");
    expect(wrapper.get('[data-testid="overview-round-deleted"]').text()).toBe("Round deleted");
    // The run's own page stays.
    expect(wrapper.get('[data-testid="overview-round-link"]').attributes("href")).toBe(`/schedule-runs/${RUN}`);
    wrapper.unmount();
  });

  it("says what is fine when nothing needs attention", async () => {
    mockApi({ "GET /overview": { body: FINE } });
    const { wrapper } = await mountApp(OverviewView);
    expect(wrapper.get('[data-testid="overview-round-none"]').text()).toBe("No round has run yet.");
    const fine = wrapper.findAll('[data-testid="overview-fine"]').map((w) => w.text());
    expect(fine).toEqual([
      "Every node is reachable.",
      "No open alerts.",
      "No repository needs attention: checks are recent and no prune failed.",
      "Every stack in a round has a copy from its last run.",
    ]);
    expect(wrapper.get('[data-testid="overview-destinations"]').text()).toContain("No destinations yet.");
    expect(wrapper.find('[data-testid="overview-unscheduled"]').exists()).toBe(false);
    wrapper.unmount();
  });

  it("before anything is added: no nodes and no stacks yet", async () => {
    mockApi({ "GET /overview": { body: { ...FINE, nodes_total: 0, stacks_total: 0 } } });
    const { wrapper } = await mountApp(OverviewView);
    expect(wrapper.get('[data-testid="overview-nodes"]').text()).toContain("No nodes yet.");
    expect(wrapper.get('[data-testid="overview-stacks"]').text()).toContain("No stacks yet.");
    wrapper.unmount();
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
    expect(wrapper.text()).toContain("nightly-example");
    wrapper.unmount();
  });

  it("explains a failed load and retries", async () => {
    const api = mockApi({ "GET /overview": [{ status: 500, body: { code: "internal" } }, { body: FINE }] });
    const { wrapper } = await mountApp(OverviewView);
    const error = wrapper.get('[data-testid="overview-error"]');
    expect(error.attributes("role")).toBe("alert");
    await error.get("button").trigger("click");
    await flushPromises();
    expect(api.find("GET", "/overview")).toHaveLength(2);
    expect(wrapper.find('[data-testid="overview-error"]').exists()).toBe(false);
    expect(wrapper.text()).toContain("Every node is reachable.");
    wrapper.unmount();
  });

  it("renders in Italian", async () => {
    mockApi({ "GET /overview": { body: BUSY } });
    const { wrapper } = await mountApp(OverviewView, { locale: "it" });
    const text = wrapper.text();
    expect(text).toContain("Panoramica");
    expect(text).toContain("Ultimo giro di backup");
    expect(text).toContain("Nodi non raggiungibili");
    expect(text).toContain("Mai collegato");
    expect(text).toContain("Ancora nessuna copia");
    expect(text).toContain("Stack in nessun giro attivo (1)");
    expect(wrapper.get(`[data-testid="overview-space-${DEST_A}"]`).text()).toBe("5 GB usati, 15 GB liberi");
    wrapper.unmount();
  });
});
