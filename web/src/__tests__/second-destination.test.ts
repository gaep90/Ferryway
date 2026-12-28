import { flushPromises } from "@vue/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import SecondDestination from "@/components/destinations/SecondDestination.vue";
import type { SecondDestination as State } from "@/lib/secondDestination";
import { mockApi, mountApp } from "./helpers";

const STACK = "0190a0b2-0000-7000-8000-000000000001";
const MAIN = "0190a0b2-0000-7000-8000-000000000002";
const OTHER = "0190a0b2-0000-7000-8000-000000000003";
const URL = `/stacks/${STACK}/second-destination`;
const NONE: State = {
  destination_id: null,
  destination_name: null,
  since: null,
  copies: 0,
  missing: 0,
  missing_copies: [],
  last_success_at: null,
  last_failure_at: null,
  last_reason: null,
  next_try_at: null,
  operation_id: null,
};
const LINKED: State = { ...NONE, destination_id: OTHER, destination_name: "nas-2", since: "2026-12-10T03:00:00Z", copies: 4 };
const dest = (id: string, name: string, enabled = true) => ({ id, name, enabled, role: "primary", status: "ok" });

afterEach(() => vi.unstubAllGlobals());
const id = (name: string) => `[data-testid="${name}"]`;

async function panel(state: State, admin = true, extra: Record<string, unknown> = {}) {
  const api = mockApi({
    [`GET ${URL}`]: { body: state },
    "GET /destinations": { body: [dest(MAIN, "nas-example"), dest(OTHER, "nas-2"), dest("x", "off-example", false)] },
    [`GET /stacks/${STACK}/destination`]: { body: { stack_id: STACK, destination_id: MAIN, destination_name: "nas-example" } },
    ...extra,
  } as Parameters<typeof mockApi>[0]);
  const { wrapper } = await mountApp(SecondDestination, { props: { stackId: STACK, stackName: "example", admin } });
  await flushPromises();
  return { api, wrapper };
}

describe("second destination", () => {
  it("offers the active destinations other than the main one", async () => {
    const { wrapper } = await panel(NONE, true, { [`PUT ${URL}`]: { body: LINKED } });
    const select = wrapper.get(id("second-select"));
    const text = select.text();
    expect(text).toContain("nas-2");
    expect(text).not.toContain("nas-example");
    expect(text).not.toContain("off-example");
  });

  it("says how many copies are missing there, and why the last try failed", async () => {
    const { wrapper } = await panel({
      ...LINKED,
      missing: 1,
      last_failure_at: "2026-12-11T03:00:00Z",
      last_reason: "target_unreachable",
      next_try_at: "2026-12-11T04:00:00Z",
    });
    expect(wrapper.get(id("second-current")).text()).toContain("Copies there: 4");
    expect(wrapper.get(id("second-missing")).text()).toContain("there: 1");
    expect(wrapper.get(id("second-failed")).text()).toContain("The second destination could not be reached.");
  });

  it("names the copies that are only on the main one before making it the main", async () => {
    const { wrapper } = await panel({
      ...LINKED,
      missing: 1,
      missing_copies: [{ id: "c", created_at: "2026-12-11T03:00:00Z" }],
    });
    await wrapper.get(id("second-promote")).trigger("click");
    expect(wrapper.get(id("second-only-main")).text()).toContain("2026");
    await wrapper.get(id("second-promote-apply")).trigger("click");
    expect(wrapper.get(id("second-promote-confirm")).text()).toContain("The name does not match.");
  });

  it("removes it after a confirmation that says the copies stay", async () => {
    const { wrapper } = await panel(LINKED, true, { [`DELETE ${URL}`]: { body: NONE } });
    await wrapper.get(id("second-remove")).trigger("click");
    expect(wrapper.get(id("second-remove-confirm")).text()).toContain("stay listed");
    await wrapper.get(id("second-remove-apply")).trigger("click");
    await flushPromises();
    expect(wrapper.get(id("second-message")).text()).toContain("nas-2 is no longer the second destination");
  });

  it("gives an observer no action, nor anyone while a copy runs", async () => {
    const observer = await panel(LINKED, false);
    expect(observer.wrapper.find(id("second-remove")).exists()).toBe(false);
    const running = await panel({ ...LINKED, operation_id: "0190a0b2-0000-7000-8000-000000000009" });
    expect(running.wrapper.find(id("second-running")).exists()).toBe(true);
    expect(running.wrapper.find(id("second-remove")).exists()).toBe(false);
  });
});
