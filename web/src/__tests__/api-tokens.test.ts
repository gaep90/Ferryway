import { flushPromises } from "@vue/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import ApiTokenSettings from "@/components/settings/ApiTokenSettings.vue";
import { mockApi, mountApp } from "./helpers";

const ID = "0190a0b2-0000-7000-8000-000000000003";
const TOKEN = {
  id: ID, name: "monitoring", created_by: "admin-example", created_at: "2026-12-01T00:00:00Z",
  expires_at: null, last_used_at: null, state: "active",
};
const id = (name: string) => `[data-testid="${name}"]`;

afterEach(() => {
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

async function confirm() {
  const input = document.querySelector<HTMLInputElement>(id("totp-input"))!;
  input.value = "123456";
  input.dispatchEvent(new Event("input"));
  await flushPromises();
  input.closest("form")!.dispatchEvent(new Event("submit", { cancelable: true }));
  await flushPromises();
}

async function open() {
  const api = mockApi({
    "GET /api-tokens": { body: [TOKEN] },
    "POST /api-tokens": { status: 201, body: { ...TOKEN, token: "fwt_shown-once" } },
    [`POST /api-tokens/${ID}/revoke`]: { body: { ...TOKEN, state: "revoked" } },
  } as Parameters<typeof mockApi>[0]);
  const { wrapper } = await mountApp(ApiTokenSettings);
  await flushPromises();
  return { api, wrapper };
}

describe("API tokens", () => {
  it("shows a new token once, after the code", async () => {
    const { api, wrapper } = await open();
    await wrapper.get("form").trigger("submit");
    expect(document.querySelector(id("totp-input"))).toBeNull(); // a name is required
    await wrapper.get(id("api-token-name")).setValue("backup report");
    await wrapper.get("form").trigger("submit");
    await flushPromises();
    await confirm();
    const call = api.calls.find((c) => c.method === "POST");
    expect(call?.body).toEqual({ name: "backup report", expires_in_days: 90 });
    expect(wrapper.get(id("api-token-shown")).text()).toContain("fwt_shown-once");
    wrapper.unmount();
  });

  it("revokes with a code", async () => {
    const { api, wrapper } = await open();
    await wrapper.get(id("api-token-revoke-monitoring")).trigger("click");
    await flushPromises();
    expect(api.calls.some((c) => c.method === "POST")).toBe(false);
    await confirm();
    expect(api.calls.some((c) => c.path.endsWith(`${ID}/revoke`))).toBe(true);
    wrapper.unmount();
  });
});
