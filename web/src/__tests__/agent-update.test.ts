import { flushPromises } from "@vue/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { AgentUpdate, NodeSettings } from "@/api/types";
import AgentUpdateSettings from "@/components/settings/AgentUpdateSettings.vue";
import { canUpdateAgent } from "@/lib/nodes";
import { useAuthStore } from "@/stores/auth";
import NodesView from "@/views/NodesView.vue";
import { ADMIN, mockApi, mountApp } from "./helpers";

const NODE = "0190a0b2-0000-7000-8000-000000000002";
const id = (name: string) => `[data-testid="${name}"]`;

afterEach(() => vi.unstubAllGlobals());

function node(update: AgentUpdate | null, reachable = true) {
  return { id: NODE, name: "node-example", status: "active" as const, reachable, agent_version: "1.0.0",
    agent_update: update, created_at: "2026-12-01T00:00:00Z" };
}
const update = (state: AgentUpdate["state"], reason: string | null = null): AgentUpdate => ({
  state, reason, retry_at: null, version: "1.1.0",
});

describe("agent update on the Nodes page", () => {
  async function page(found: AgentUpdate | null) {
    const api = mockApi({
      "GET /nodes": { body: [node(found)] },
      "GET /portainer/instances": { body: [] },
      [`POST /nodes/${NODE}/update-agent`]: { status: 202, body: { operation_id: NODE } },
    } as Parameters<typeof mockApi>[0]);
    const { wrapper } = await mountApp(NodesView, { path: "/nodes" });
    useAuthStore().setUser(ADMIN);
    await flushPromises();
    return { api, wrapper };
  }

  it("says why an update failed and starts it again", async () => {
    const { api, wrapper } = await page(update("failed", "not_connected"));
    const text = wrapper.get(id("agent-update-node-example")).text();
    expect(text).toContain("1.1.0");
    expect(text).toContain("did not connect within 3 minutes");
    await wrapper.get(id("update-agent-node-example")).trigger("click");
    await flushPromises();
    expect(api.calls.some((c) => c.method === "POST" && c.path.endsWith("/update-agent"))).toBe(true);
    expect(wrapper.text()).toContain("Update of the agent on node-example started.");
    wrapper.unmount();
  });

  it("has no button for an agent that cannot update itself", async () => {
    const { wrapper } = await page(update("by_hand"));
    expect(wrapper.get(id("agent-update-node-example")).text()).toContain("by hand once");
    expect(wrapper.find(id("update-agent-node-example")).exists()).toBe(false);
    wrapper.unmount();
  });

  it("is offered only when it can start", () => {
    expect(canUpdateAgent(node(update("waiting")))).toBe(true);
    expect(canUpdateAgent(node(update("waiting"), false))).toBe(false);
    expect(canUpdateAgent(node(update("updating")))).toBe(false);
    expect(canUpdateAgent(node(null))).toBe(false);
  });
});

describe("agent update settings", () => {
  const STATE: NodeSettings = { cert_lifetime_seconds: 1, agent_image: "registry.example.test/agent:1.1.0", agent_auto_update: true };
  async function settings(admin: boolean) {
    const api = mockApi({
      "GET /settings/nodes": { body: STATE },
      "PATCH /settings/nodes": { body: { ...STATE, agent_auto_update: false } },
    } as Parameters<typeof mockApi>[0]);
    const { wrapper } = await mountApp(AgentUpdateSettings, { props: { admin } });
    await flushPromises();
    return { api, wrapper };
  }

  it("is switched off with a code", async () => {
    const { api, wrapper } = await settings(true);
    await wrapper.get(id("agent-update-enabled")).trigger("click");
    await flushPromises();
    expect(api.calls.some((c) => c.method === "PATCH")).toBe(false); // not before the code
    const input = document.querySelector<HTMLInputElement>(id("totp-input"));
    expect(input).not.toBeNull();
    wrapper.unmount();
  });

  it("is read-only for observers", async () => {
    const { wrapper } = await settings(false);
    expect(wrapper.find(id("agent-update-enabled")).exists()).toBe(false);
    expect(wrapper.get(id("agent-update-readonly")).text()).toBe("On");
    wrapper.unmount();
  });
});
