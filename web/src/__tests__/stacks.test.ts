import { flushPromises } from "@vue/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useAuthStore } from "@/stores/auth";
import StacksView from "@/views/StacksView.vue";
import { ADMIN, mockApi, mountApp, OBSERVER } from "./helpers";
import { COMPOSE, MISSING, NODE_A, NODE_B, PORTAINER_STACK, SINGLE } from "./stack-fixtures";

const T0 = Date.parse("2026-12-10T10:00:00Z");

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval", "Date"], now: T0 });
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

async function mountAs(user: typeof ADMIN | typeof OBSERVER, locale: "en" | "it" = "en", path = "/stacks") {
  const ctx = await mountApp(StacksView, { path, locale });
  useAuthStore().setUser(user);
  await flushPromises();
  return ctx;
}

describe("stacks page", () => {
  it("groups stacks by node and shows kind, containers, health and definition as text and icon, in Italian", async () => {
    mockApi({
      "GET /nodes": { body: [NODE_A, NODE_B] },
      "GET /stacks": { body: { items: [PORTAINER_STACK, SINGLE, COMPOSE, MISSING] } },
    });
    const { wrapper: w } = await mountAs(ADMIN, "it");

    const groupA = w.get('[data-testid="stack-group-node-example"]');
    expect(groupA.findAll("tbody tr").map((r) => r.attributes("data-testid"))).toEqual([
      "stack-row-app-example",
      "stack-row-old-example",
      "stack-row-wiki-example",
    ]);

    const compose = w.get('[data-testid="stack-row-app-example"]');
    expect(compose.get('[data-testid="stack-kind"]').text()).toBe("Progetto Compose");
    expect(compose.find('[data-testid="stack-kind"] svg').exists()).toBe(true);
    expect(compose.get('[data-testid="stack-containers"]').text()).toBe("2 di 2 in esecuzione");
    expect(compose.text()).toContain("Sano");
    expect(compose.get('[data-testid="drift"]').text()).toBe("Aggiornata");
    expect(compose.find('[data-testid="drift"] svg').exists()).toBe(true);
    expect(compose.find('[data-testid="badge-database"]').exists()).toBe(true);
    expect(compose.find('[data-testid="badge-missing"]').exists()).toBe(false);
    expect(compose.text()).toContain("30 secondi fa");
    expect(compose.get("a").attributes("href")).toBe(`/stacks/${COMPOSE.id}`);

    const portainer = w.get('[data-testid="stack-row-wiki-example"]');
    expect(portainer.get('[data-testid="stack-kind"]').text()).toBe("Stack di Portainer");
    expect(portainer.get('[data-testid="drift"]').text()).toBe("Letta da Portainer");
    expect(portainer.text()).toContain("Non sano");
    expect(portainer.find('[data-testid="badge-database"]').exists()).toBe(false);

    const missing = w.get('[data-testid="stack-row-old-example"]');
    expect(missing.get('[data-testid="badge-missing"]').text()).toBe("Scomparso");
    expect(missing.get('[data-testid="drift"]').text()).toBe("File Compose non trovato sul nodo");

    // A standalone container is a backup unit of its own, labelled "Container".
    const single = w.get('[data-testid="stack-group-node-example-2"] [data-testid="stack-row-tool-example"]');
    expect(single.get('[data-testid="stack-kind"]').text()).toBe("Container");
    expect(single.get('[data-testid="stack-kind"]').attributes("data-kind")).toBe("container");
    expect(single.get('[data-testid="drift"]').text()).toBe("Letta da Docker");
    expect(single.get('[data-testid="drift"]').attributes("data-drift")).toBe("not_applicable");
    expect(single.text()).toContain("Nessun controllo di salute");
    w.unmount();
  });

  it("filters by node and status through the API and keeps the filter in the address", async () => {
    const api = mockApi({ "GET /nodes": { body: [NODE_A, NODE_B] }, "GET /stacks": { body: [COMPOSE] } });
    const { wrapper: w, router } = await mountAs(ADMIN);
    await w.get('[data-testid="filter-node"]').setValue(NODE_B.id);
    await flushPromises();
    const last = api.find("GET", "/stacks").at(-1)!;
    expect(last.query.get("node_id")).toBe(NODE_B.id);
    expect(router.currentRoute.value.query.node).toBe(NODE_B.id);
    await w.get('[data-testid="filter-status"]').setValue("missing");
    await flushPromises();
    expect(api.find("GET", "/stacks").at(-1)!.query.get("status")).toBe("missing");
    w.unmount();
  });

  it("polls every 5 seconds as a background refresh and stops when left", async () => {
    const api = mockApi({ "GET /nodes": { body: [NODE_A] }, "GET /stacks": { body: [COMPOSE] } });
    const { wrapper: w } = await mountAs(OBSERVER);
    const count = () => api.find("GET", "/stacks").length;
    expect(count()).toBe(1);
    await vi.advanceTimersByTimeAsync(5000);
    await flushPromises();
    expect(count()).toBe(2);
    expect(api.find("GET", "/stacks")[1]!.headers["x-ferryway-background"]).toBe("1");
    w.unmount();
    await vi.advanceTimersByTimeAsync(30_000);
    expect(count()).toBe(2);
  });

  it("lets administrators ask for a fresh inventory; observers only read", async () => {
    const api = mockApi({
      "GET /nodes": { body: [NODE_A] },
      "GET /stacks": { body: [COMPOSE] },
      [`POST /nodes/${NODE_A.id}/inventory`]: { status: 202, body: { operation_id: "op-1" } },
      [`POST /stacks/${COMPOSE.id}/definition/read`]: { status: 202, body: { operation_id: "op-2" } },
    });
    const { wrapper: w } = await mountAs(ADMIN);
    await w.get('[data-testid="inventory-node-example"]').trigger("click");
    await flushPromises();
    expect(api.find("POST", `/nodes/${NODE_A.id}/inventory`)).toHaveLength(1);
    expect(w.get('[data-testid="stacks-notice"]').text()).toContain("A new reading was asked of node-example");
    expect(api.find("POST", `/stacks/${COMPOSE.id}/definition/read`)).toHaveLength(1); // every stack of the node
    w.unmount();

    mockApi({ "GET /nodes": { body: [NODE_A] }, "GET /stacks": { body: [COMPOSE] } });
    const { wrapper: o } = await mountAs(OBSERVER);
    expect(o.find('[data-testid="inventory-node-example"]').exists()).toBe(false);
    o.unmount();
  });

  it("explains an agent that cannot answer the inventory request", async () => {
    mockApi({
      "GET /nodes": { body: [NODE_A] },
      "GET /stacks": { body: [COMPOSE] },
      [`POST /nodes/${NODE_A.id}/inventory`]: { status: 409, body: { detail: "x", code: "node_not_connected" } },
    });
    const { wrapper: w } = await mountAs(ADMIN);
    await w.get('[data-testid="inventory-node-example"]').trigger("click");
    await flushPromises();
    expect(w.get('[data-testid="stacks-notice"]').text()).toContain("The node is not connected right now");
    w.unmount();
  });

  it("says what to do when nothing was found yet", async () => {
    mockApi({ "GET /nodes": { body: [] }, "GET /stacks": { body: [] } });
    const { wrapper: w } = await mountAs(ADMIN);
    expect(w.get('[data-testid="stacks-empty"]').text()).toContain("Add a node first");
    w.unmount();
  });
});
