import { flushPromises } from "@vue/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import TelemetrySettings from "@/components/settings/TelemetrySettings.vue";
import { mockApi, mountApp } from "./helpers";

const id = (name: string) => `[data-testid="${name}"]`;
const STATE = {
  enabled: false,
  receiver: "https://telemetry.example.test/v1",
  message: { format: 1, installation: null, version: "1.0.0", nodes: 2, stacks: 5, destination_kinds: ["sftp"] },
  last_sent_at: null,
};

afterEach(() => {
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

async function open(state: object) {
  const api = mockApi({ "GET /settings/telemetry": { body: state }, "PUT /settings/telemetry": { body: { ...state, enabled: true } } } as Parameters<typeof mockApi>[0]);
  const { wrapper } = await mountApp(TelemetrySettings);
  await flushPromises();
  return { api, wrapper };
}

describe("telemetry settings", () => {
  it("is off, shows the whole message and is switched on without a code", async () => {
    const { api, wrapper } = await open(STATE);
    expect(JSON.parse(wrapper.get(id("telemetry-message")).text())).toEqual(STATE.message);
    await wrapper.get(id("telemetry-enabled")).trigger("click");
    await flushPromises();
    expect(document.querySelector(id("totp-input"))).toBeNull();
    expect(api.calls.filter((c) => c.method === "PUT").map((c) => c.body)).toEqual([{ enabled: true }]);
    wrapper.unmount();
  });

  it("has no switch when this build has no receiver", async () => {
    const { wrapper } = await open({ ...STATE, receiver: null });
    expect(wrapper.find(id("telemetry-enabled")).exists()).toBe(false);
    expect(wrapper.find(id("telemetry-absent")).exists()).toBe(true);
    wrapper.unmount();
  });
});
