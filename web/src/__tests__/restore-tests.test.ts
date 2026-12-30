import { flushPromises } from "@vue/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import StackRestoreTests from "@/components/restore/StackRestoreTests.vue";
import RestoreTestSettings from "@/components/settings/RestoreTestSettings.vue";
import { parseInterval, type RestoreTest, type RestoreTestState } from "@/lib/restoreTests";
import { mockApi, mountApp } from "./helpers";

const STACK = "0190a0b2-0000-7000-8000-000000000001";
const NODE = "0190a0b2-0000-7000-8000-000000000002";
const LIST = `GET /stacks/${STACK}/restore-tests`;

const PASSED: RestoreTest = {
  id: "0190a0b2-0000-7000-8000-000000000003",
  operation_id: "0190a0b2-0000-7000-8000-000000000004",
  copy_id: null,
  copy_time: "2026-12-10T03:00:00Z",
  node_id: NODE,
  node_name: "node-example",
  requested_by: "system",
  requested_by_name: "system",
  outcome: "passed",
  reason: null,
  created_at: "2026-12-13T04:00:00Z",
  started_at: "2026-12-13T04:00:00Z",
  finished_at: "2026-12-13T04:02:00Z",
  files: 1234,
  bytes: 5_000_000,
};
const STATE: RestoreTestState = {
  enabled: true,
  interval_days: 30,
  node_id: null,
  next_at: "2027-01-17T04:00:00Z",
  blocked: null,
};
const NODES = { body: [{ id: NODE, name: "node-example", status: "active" }] };

afterEach(() => vi.unstubAllGlobals());

async function panel(tests: RestoreTest[], admin = true, extra: Record<string, unknown> = {}) {
  const api = mockApi({ [LIST]: { body: tests }, ...extra } as Parameters<typeof mockApi>[0]);
  const { wrapper } = await mountApp(StackRestoreTests, { props: { stackId: STACK, admin } });
  await flushPromises();
  return { api, wrapper };
}
const id = (name: string) => `[data-testid="${name}"]`;

describe("last tested restore", () => {
  it("says so when no copy was ever tested, also after a test that did not run", async () => {
    const { wrapper } = await panel([{ ...PASSED, outcome: "not_run", reason: "node_busy", files: null }]);
    expect(wrapper.find(id("restore-test-none")).exists()).toBe(true);
    expect(wrapper.text()).toContain("The node was busy with other operations.");
  });

  it("shows the last outcome, not the test that did not run after it", async () => {
    const { wrapper } = await panel([{ ...PASSED, id: "x", outcome: "cancelled" }, PASSED]);
    const last = wrapper.get(id("restore-test-last")).text();
    expect(last).toContain("Passed");
    expect(last).toContain("1,234 files");
    expect(last).toContain("node-example");
  });

  it("explains a failure", async () => {
    const { wrapper } = await panel([{ ...PASSED, outcome: "failed", reason: "different" }]);
    expect(wrapper.get(id("restore-test-last")).text()).toContain("not what the copy lists");
  });

  it("starts a test and says why one cannot start", async () => {
    const start = `POST /stacks/${STACK}/restore-test`;
    const { api, wrapper } = await panel([], true, {
      [start]: { status: 409, body: { detail: "no", code: "no_testable_copy" } },
    });
    await wrapper.get(id("restore-test-start")).trigger("click");
    await flushPromises();
    expect(api.calls.some((c) => c.method === "POST")).toBe(true);
    expect(wrapper.get(id("restore-test-error")).text()).toContain("no copy that can be tested");
  });

  it("has no button for observers, and none to press while a test runs", async () => {
    expect((await panel([], false)).wrapper.find(id("restore-test-start")).exists()).toBe(false);
    const { wrapper } = await panel([{ ...PASSED, outcome: "open", finished_at: null }]);
    expect(wrapper.get(id("restore-test-start")).attributes("disabled")).toBeDefined();
    expect(wrapper.find(id("restore-test-running")).exists()).toBe(true);
  });
});

describe("restore test settings", () => {
  async function settings(state: RestoreTestState, admin = true) {
    const api = mockApi({
      "GET /settings/restore-test": { body: state },
      "PUT /settings/restore-test": { body: { ...state, node_id: NODE, interval_days: 14 } },
      "GET /nodes": NODES,
    } as Parameters<typeof mockApi>[0]);
    const { wrapper } = await mountApp(RestoreTestSettings, { props: { admin } });
    await flushPromises();
    return { api, wrapper };
  }

  it("saves the interval and the test node", async () => {
    const { api, wrapper } = await settings(STATE);
    await wrapper.get(id("restore-test-interval")).setValue("14");
    await wrapper.get(id("restore-test-node")).setValue(NODE);
    await wrapper.get("form").trigger("submit");
    await flushPromises();
    const put = api.calls.find((c) => c.method === "PUT");
    expect(put?.body).toEqual({ enabled: true, interval_days: 14, node_id: NODE });
    expect(wrapper.find(id("restore-test-saved")).exists()).toBe(true);
  });

  it("refuses an interval out of range and shows why nothing can be tested", async () => {
    const { wrapper } = await settings({ ...STATE, blocked: "agent_outdated" });
    expect(wrapper.get(id("restore-test-blocked")).text()).toContain("too old");
    await wrapper.get(id("restore-test-interval")).setValue("3");
    expect(wrapper.get(id("restore-test-save")).attributes("disabled")).toBeDefined();
    expect([parseInterval("6"), parseInterval("7"), parseInterval("365"), parseInterval("366"), parseInterval("1.5")]).toEqual([
      null, 7, 365, null, null,
    ]);
  });

  it("is read-only for observers", async () => {
    const { wrapper } = await settings({ ...STATE, node_id: NODE }, false);
    expect(wrapper.find("form").exists()).toBe(false);
    expect(wrapper.get(id("restore-test-readonly")).text()).toBe("Every 30 days, on the node node-example.");
  });
});
