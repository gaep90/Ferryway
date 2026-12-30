import { flushPromises, type VueWrapper } from "@vue/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "@/api/client";
import type { NodeInfo } from "@/api/types";
import { errorKey } from "@/lib/errors";
import { dockerOutdated, enrollmentDeadline, formatCountdown, nodeState, sameNodeName } from "@/lib/nodes";
import { useAuthStore } from "@/stores/auth";
import NodesView from "@/views/NodesView.vue";
import { ADMIN, mockApi, mountApp, OBSERVER, STEP_UP_REFUSED } from "./helpers";
import { ENVIRONMENTS, INSTANCE } from "./stack-fixtures";

const T0 = Date.parse("2026-12-10T10:00:00Z");

const CONNECTED: NodeInfo = {
  id: "0190a0b2-0000-7000-8000-0000000000a1",
  name: "node-example",
  status: "active",
  agent_version: "0.3.0",
  protocol_version: 1,
  docker_version: "29.1.0",
  docker_api_version: "1.51",
  architecture: "amd64",
  last_seen_at: "2026-12-10T09:59:50Z",
  connected: true,
  reachable: true,
  clock_skew_ms: 120,
  docker_reachable: true,
  agent_outdated: false,
  created_at: "2026-12-01T08:00:00Z",
};

const LOST: NodeInfo = {
  ...CONNECTED,
  id: "0190a0b2-0000-7000-8000-0000000000a2",
  name: "node-example-2",
  agent_version: "0.2.0",
  protocol_version: 0,
  last_seen_at: "2026-12-10T09:40:00Z",
  connected: false,
  reachable: false,
  clock_skew_ms: -185_000,
  agent_outdated: true,
};

const REVOKED: NodeInfo = {
  ...CONNECTED,
  id: "0190a0b2-0000-7000-8000-0000000000a3",
  name: "node-example-3",
  status: "revoked",
  last_seen_at: null,
  connected: false,
  reachable: false,
};

const ENROLLMENT = {
  token: "invented-token-0000",
  expires_at: new Date(T0 + 15 * 60_000).toISOString(),
  command:
    "docker run -d --name ferryway-agent -e FERRYWAY_CENTRAL_URL=https://central.example.test:8443 -e FERRYWAY_ENROLL_TOKEN=invented-token-0000 ferryway-agent:dev",
  ca_fingerprint: "AB:CD:EF",
  agent_url: "https://central.example.test:8443",
};

let visibility: DocumentVisibilityState = "visible";

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval", "Date"], now: T0 });
  visibility = "visible";
  Object.defineProperty(document, "visibilityState", { configurable: true, get: () => visibility });
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

async function mountAs(user: typeof ADMIN | typeof OBSERVER, locale: "en" | "it" = "en") {
  const ctx = await mountApp(NodesView, { path: "/nodes", locale });
  useAuthStore().setUser(user);
  await flushPromises();
  return ctx;
}

async function submitForm(w: VueWrapper, testid: string) {
  w.get(`[data-testid="${testid}"]`).element.closest("form")!.dispatchEvent(new Event("submit"));
  await flushPromises();
}

async function confirmStepUp(w: VueWrapper, code: string) {
  await w.get('[data-testid="totp-input"]').setValue(code);
  await submitForm(w, "stepup-submit");
}

async function tick(ms: number) {
  await vi.advanceTimersByTimeAsync(ms);
  await flushPromises();
}

/** The dialog that asks to confirm without a code. */
async function confirmPlain(w: VueWrapper) {
  expect(w.text()).not.toContain("6-digit code");
  await submitForm(w, "stepup-submit");
}

describe("nodes page", () => {
  it("shows state as text and icon, versions, outdated agents, clock skew and last contact, in Italian", async () => {
    mockApi({ "GET /nodes": { body: [CONNECTED, LOST, REVOKED] } });
    const { wrapper: w } = await mountAs(ADMIN, "it");

    const ok = w.get('[data-testid="node-row-node-example"]');
    expect(ok.text()).toContain("Collegato");
    expect(ok.find('[data-state="connected"] svg').exists()).toBe(true);
    expect(ok.text()).toContain("0.3.0");
    expect(ok.text()).toContain("29.1.0");
    expect(ok.text()).toContain("10 secondi fa");
    expect(ok.find('[data-testid="outdated"]').exists()).toBe(false);
    expect(ok.find('[data-testid="clock-skew"]').exists()).toBe(false);

    const lost = w.get('[data-testid="node-row-node-example-2"]');
    expect(lost.text()).toContain("Non raggiungibile");
    expect(lost.get('[data-testid="outdated"]').text()).toContain("Agente da aggiornare");
    expect(lost.get('[data-testid="clock-skew"]').text()).toContain("3 minuti");
    expect(w.get('[data-testid="nodes-outdated"]').text()).toContain("Agenti da aggiornare: 1");

    const revoked = w.get('[data-testid="node-row-node-example-3"]');
    expect(revoked.text()).toContain("Revocato");
    expect(revoked.text()).toContain("Mai");
    expect(revoked.find('[data-testid="delete-node-example-3"]').exists()).toBe(true);
    expect(revoked.find('[data-testid="revoke-node-example-3"]').exists()).toBe(false);
    w.unmount();
  });

  it("is read-only for observers", async () => {
    mockApi({ "GET /nodes": { body: [CONNECTED, REVOKED] } });
    const { wrapper: w } = await mountAs(OBSERVER);
    expect(w.find('[data-testid="node-add"]').exists()).toBe(false);
    expect(w.find('[data-testid="revoke-node-example"]').exists()).toBe(false);
    expect(w.find('[data-testid="delete-node-example-3"]').exists()).toBe(false);
    w.unmount();
  });

  it("polls every 5 seconds only while the page is visible, and stops when left", async () => {
    const api = mockApi({ "GET /nodes": { body: [CONNECTED] } });
    const { wrapper: w } = await mountAs(ADMIN);
    const count = () => api.find("GET", "/nodes").length;
    const background = () => api.find("GET", "/nodes").map((c) => c.headers["x-ferryway-background"] ?? null);
    expect(count()).toBe(1);
    await tick(5000);
    expect(count()).toBe(2);
    // Opening the page is user activity; timer refreshes are marked so the central does not
    // count them as activity (the session still ends after 30 idle minutes).
    expect(background()).toEqual([null, "1"]);
    await tick(5000);
    expect(count()).toBe(3);

    visibility = "hidden";
    document.dispatchEvent(new Event("visibilitychange"));
    await tick(30_000);
    expect(count()).toBe(3);

    visibility = "visible";
    document.dispatchEvent(new Event("visibilitychange"));
    await flushPromises();
    expect(count()).toBe(4);
    await tick(5000);
    expect(count()).toBe(5);

    w.unmount();
    await tick(30_000);
    expect(count()).toBe(5);
  });

  it("keeps the last list and warns when a refresh fails", async () => {
    mockApi({ "GET /nodes": [{ body: [CONNECTED] }, { status: 503 }, { body: [CONNECTED] }] });
    const { wrapper: w } = await mountAs(ADMIN);
    await tick(5000);
    expect(w.find('[data-testid="node-row-node-example"]').exists()).toBe(true);
    expect(w.find('[data-testid="nodes-stale"]').exists()).toBe(true);
    await tick(5000);
    expect(w.find('[data-testid="nodes-stale"]').exists()).toBe(false);
    w.unmount();
  });

  it("adds a node without a code: command with copy button and countdown, then the agent connects", async () => {
    const writeText = vi.fn(async () => {});
    vi.stubGlobal("navigator", { ...navigator, clipboard: { writeText } });
    const api = mockApi({
      "GET /nodes": [{ body: [] }, { body: [] }, { body: [CONNECTED] }],
      "POST /nodes/enrollment": { body: ENROLLMENT },
    });
    const { wrapper: w } = await mountAs(ADMIN);
    expect(w.find('[data-testid="nodes-empty"]').exists()).toBe(true);
    expect(w.find('[data-testid="nodes-empty"] [data-illustration="no-nodes"]').exists()).toBe(true);

    await w.get('[data-testid="node-add"]').trigger("click");
    const portainer = w.get('[data-testid="method-portainer"]');
    expect(portainer.get("input").attributes("disabled")).toBeDefined();
    expect(portainer.text()).toContain("Connect a Portainer instance first");

    await submitForm(w, "node-add-submit");
    expect(w.text()).toContain("This field is required.");
    await w.get('[data-testid="node-name"]').setValue("  node-example ");
    await submitForm(w, "node-add-submit");

    const post = api.find("POST", "/nodes/enrollment")[0]!;
    expect(post.body).toEqual({ name: "node-example", remote: false });
    expect(post.headers["x-ferryway-totp"]).toBeUndefined();

    expect(w.get('[data-testid="command-text"]').text()).toBe(ENROLLMENT.command);
    expect(w.get('[data-testid="enrol-countdown"]').text()).toContain("15:00");
    expect(w.get('[data-testid="enrol-fingerprint"]').text()).toBe("AB:CD:EF");
    // The token is shown only inside the command.
    expect(w.text().split(ENROLLMENT.token).length - 1).toBe(1);

    const copy = w.findAll("button").find((b) => b.text() === "Copy command")!;
    await copy.trigger("click");
    await flushPromises();
    expect(writeText).toHaveBeenCalledWith(ENROLLMENT.command);

    await tick(1000);
    expect(w.get('[data-testid="enrol-countdown"]').text()).toContain("14:59");

    // Next poll still empty, the one after shows the node.
    await tick(5000);
    expect(w.find('[data-testid="enrol-connected"]').exists()).toBe(true);
    expect(w.find('[data-testid="command-text"]').exists()).toBe(false);
    expect(w.text()).toContain("node-example is connected");

    await w.get('[data-testid="enrol-close"]').trigger("click");
    await flushPromises();
    expect(w.text()).not.toContain(ENROLLMENT.token);
    w.unmount();
  });

  it("ignores the late failure of a Portainer instance that is no longer chosen", async () => {
    const slow = { ...INSTANCE, id: "0190a0b2-0000-7000-8000-0000000000b8", name: "a-slow" };
    const api = mockApi({
      "GET /nodes": { body: [] },
      "GET /portainer-instances": { body: [slow, { ...INSTANCE, name: "b-quick" }] },
      [`GET /portainer-instances/${slow.id}/environments`]: { status: 502, body: { code: "unreachable" } },
      [`GET /portainer-instances/${INSTANCE.id}/environments`]: { body: ENVIRONMENTS },
    });
    let release = () => {};
    const held = new Promise<void>((resolve) => (release = resolve));
    vi.stubGlobal("fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).includes(slow.id)) await held;
      return api.fetchMock(input, init);
    });
    const { wrapper: w } = await mountAs(ADMIN);
    await w.get('[data-testid="node-add"]').trigger("click");
    await flushPromises();
    await w.get('[data-testid="method-portainer"] input').setValue(true);
    await w.get('[data-testid="portainer-instance"]').setValue(INSTANCE.id);
    await flushPromises();
    expect(w.find('[data-testid="portainer-environment"]').exists()).toBe(true);
    release();
    await flushPromises();
    expect(w.find('[data-testid="portainer-environment"]').exists()).toBe(true);
    w.unmount();
  });

  it("installs the agent through Portainer on an environment that is up, supported and not a node yet", async () => {
    const api = mockApi({
      "GET /nodes": [{ body: [] }, { body: [] }, { body: [{ ...CONNECTED, name: "node-portainer" }] }],
      "GET /portainer-instances": { body: [INSTANCE] },
      [`GET /portainer-instances/${INSTANCE.id}/environments`]: { body: ENVIRONMENTS },
      "POST /nodes/enrollment/portainer": { status: 201, body: { node_pending: "node-portainer", expires_at: ENROLLMENT.expires_at } },
    });
    const { wrapper: w } = await mountAs(ADMIN, "it");
    await w.get('[data-testid="node-add"]').trigger("click");
    await flushPromises();
    const portainer = w.get('[data-testid="method-portainer"] input');
    // Portainer is the first choice when an instance is registered.
    expect(portainer.attributes("disabled")).toBeUndefined();
    expect((portainer.element as HTMLInputElement).checked).toBe(true);

    // "local" is already a node, "agent-down" is down, "kube" is not supported, "clone" shares
    // its engine ID.
    const options = w.findAll('[data-testid="portainer-environment"] option').map((o) => o.text());
    expect(options).toEqual(["agent-free", "edge-site"]);
    // An Edge Agent proposes "outside the network"; the others the same network.
    const far = () => (w.get('[data-testid="reach-far"]').element as HTMLInputElement).checked;
    expect(far()).toBe(false);
    await w.get('[data-testid="portainer-environment"]').setValue("4");
    await flushPromises();
    expect(far()).toBe(true);
    await w.get('[data-testid="portainer-environment"]').setValue("2");
    await flushPromises();
    expect(far()).toBe(false);
    expect(w.text()).toContain("Compaiono solo gli ambienti Docker attivi");

    expect((w.get('[data-testid="node-name"]').element as HTMLInputElement).value).toBe("agent-free");
    await w.get('[data-testid="node-name"]').setValue("node-portainer");
    await submitForm(w, "node-add-submit");
    const summary = w.get('[data-testid="stepup-summary"]').text();
    for (const part of ["nell'ambiente agent-free di portainer-example", "node-portainer", "ferryway-agent-state", "socket di Docker"])
      expect(summary).toContain(part);
    expect(api.find("POST", "/nodes/enrollment/portainer")).toHaveLength(0);
    await confirmPlain(w);
    const post = api.find("POST", "/nodes/enrollment/portainer")[0]!;
    expect(post.body).toEqual({ name: "node-portainer", instance_id: INSTANCE.id, endpoint_id: 2, remote: false });
    expect(post.headers["x-ferryway-totp"]).toBeUndefined();
    expect(api.find("POST", "/nodes/enrollment")).toHaveLength(0);

    const panel = w.get('[data-testid="portainer-install-panel"]');
    expect(panel.text()).toContain("In attesa dell'agente di node-portainer");
    expect(w.find('[data-testid="command-text"]').exists()).toBe(false);

    await tick(5000);
    expect(w.find('[data-testid="install-connected"]').exists()).toBe(true);
    expect(w.text()).toContain("node-portainer è collegato");
    expect(w.text()).toContain("Per toglierlo: revoca il nodo");
    w.unmount();
  });

  it("asks the public address for a node outside the network and checks who answers before going on", async () => {
    const address = "/settings/nodes/public-address";
    const api = mockApi({
      "GET /nodes": { body: [] },
      "GET /settings/nodes": { body: { public_host: null, public_port: 443 } },
      [`PUT ${address}`]: [
        { body: { host: "agents.example.test", port: 443, check: "other_certificate" } },
        { body: { host: "agents.example.test", port: 443, check: "ok" } },
      ],
      "POST /nodes/enrollment": { body: ENROLLMENT },
    });
    const { wrapper: w } = await mountAs(ADMIN, "it");
    await w.get('[data-testid="node-add"]').trigger("click");
    await flushPromises();
    await w.get('[data-testid="node-name"]').setValue("far-example");
    await w.get('[data-testid="reach-far"]').trigger("change");
    await flushPromises();
    expect(w.get('[data-testid="node-add-submit"]').attributes("disabled")).toBeDefined();
    await w.get('[data-testid="reach-host"]').setValue("agents.example.test");
    await w.get('[data-testid="reach-save"]').trigger("click");
    await flushPromises();
    expect(api.find("PUT", address)[0]!.body).toEqual({ host: "agents.example.test", port: 443 });
    expect(w.get('[data-testid="reach-check"]').text()).toContain("Risponde un altro servizio");
    await w.get('[data-testid="reach-again"]').trigger("click");
    await flushPromises();
    expect(w.get('[data-testid="reach-check"]').text()).toContain("il collegamento funziona");
    await submitForm(w, "node-add-submit");
    expect(api.find("POST", "/nodes/enrollment")[0]!.body).toEqual({ name: "far-example", remote: true });
    w.unmount();
  });

  it("sets and removes the upload limit of a node", async () => {
    const url = `/nodes/${CONNECTED.id}/upload-limit`;
    const api = mockApi({
      "GET /nodes": { body: [{ ...CONNECTED, remote: true }] },
      [`GET /nodes/${CONNECTED.id}`]: {
        body: {
          ...CONNECTED,
          upload_limit_mbit: 20,
          unattached_volumes: [],
          unattached_networks: [],
          excluded_ferryway_containers: 0,
          inventory_warnings: [],
        },
      },
      [`PUT ${url}`]: { body: CONNECTED },
    });
    const { wrapper: w } = await mountAs(ADMIN, "it");
    expect(w.get('[data-testid="node-remote"]').text()).toBe("Fuori dalla rete");
    const details = w.get('[data-testid="node-details"]');
    (details.element as HTMLDetailsElement).open = true;
    await details.trigger("toggle");
    await flushPromises();
    const field = w.get('[data-testid="upload-limit"]');
    expect((field.element as HTMLInputElement).value).toBe("20");
    await field.setValue("10");
    await submitForm(w, "upload-limit-save");
    await field.setValue("");
    await submitForm(w, "upload-limit-save");
    expect(api.find("PUT", url).map((c) => c.body)).toEqual([{ megabits: 10 }, { megabits: null }]);
    w.unmount();
  });

  it("says what to check when the agent installed through Portainer does not connect", async () => {
    mockApi({
      "GET /nodes": { body: [] },
      "GET /portainer-instances": { body: [INSTANCE] },
      [`GET /portainer-instances/${INSTANCE.id}/environments`]: { body: ENVIRONMENTS },
      "POST /nodes/enrollment/portainer": { status: 201, body: { expires_at: ENROLLMENT.expires_at } },
    });
    const { wrapper: w } = await mountAs(ADMIN);
    await w.get('[data-testid="node-add"]').trigger("click");
    await flushPromises();
    await w.get('[data-testid="method-portainer"] input').setValue(true);
    await flushPromises();
    await w.get('[data-testid="node-name"]').setValue("node-portainer");
    await submitForm(w, "node-add-submit");
    await confirmPlain(w);
    expect(w.find('[data-testid="install-slow"]').exists()).toBe(false);
    await tick(2 * 60_000);
    expect(w.get('[data-testid="install-slow"]').text()).toContain("open the container ferryway-agent");
    w.unmount();
  });

  it("explains an existing agent container when installing through Portainer", async () => {
    mockApi({
      "GET /nodes": { body: [] },
      "GET /portainer-instances": { body: [INSTANCE] },
      [`GET /portainer-instances/${INSTANCE.id}/environments`]: { body: ENVIRONMENTS },
      "POST /nodes/enrollment/portainer": { status: 409, body: { detail: "exists", code: "agent_container_exists" } },
    });
    const { wrapper: w } = await mountAs(ADMIN);
    await w.get('[data-testid="node-add"]').trigger("click");
    await flushPromises();
    await w.get('[data-testid="method-portainer"] input').setValue(true);
    await flushPromises();
    await w.get('[data-testid="node-name"]').setValue("node-portainer");
    await submitForm(w, "node-add-submit");
    await confirmPlain(w);
    expect(w.text()).toContain("A container named ferryway-agent already exists in this environment");
    w.unmount();
  });

  it("shows duplicate engine IDs, a stale inventory and the Portainer link on the node", async () => {
    mockApi({
      "GET /nodes": {
        body: [
          { ...CONNECTED, portainer_match: "duplicate_engine_id", inventory_stale: true },
          { ...LOST, portainer_match: "matched" },
        ],
      },
    });
    const { wrapper: w } = await mountAs(OBSERVER);
    const row = w.get('[data-testid="node-row-node-example"]');
    expect(row.get('[data-testid="duplicate-engine"]').text()).toContain("Same Docker engine ID");
    expect(row.get('[data-testid="inventory-stale"]').text()).toContain("older than 30 minutes");
    expect(w.get('[data-testid="node-row-node-example-2"] [data-testid="portainer-linked"]').text()).toBe("Linked to Portainer");
    w.unmount();
  });

  it("shows unattached volumes and networks, excluded containers and inventory warnings on request", async () => {
    mockApi({
      "GET /nodes": { body: [CONNECTED] },
      [`GET /nodes/${CONNECTED.id}`]: {
        body: {
          ...CONNECTED,
          unattached_volumes: ["orphan_cache"],
          unattached_networks: ["orphan_default"],
          excluded_ferryway_containers: 2,
          inventory_warnings: ["own_container_not_found", "config_files_comma:shop", "something_new"],
        },
      },
    });
    const { wrapper: w } = await mountAs(OBSERVER, "it");
    const details = w.get('[data-testid="node-details"]');
    (details.element as HTMLDetailsElement).open = true;
    await details.trigger("toggle");
    await flushPromises();
    expect(details.get('[data-testid="unattached-volumes"]').text()).toBe("orphan_cache");
    expect(details.get('[data-testid="unattached-networks"]').text()).toBe("orphan_default");
    expect(details.get('[data-testid="node-excluded"]').text()).toContain("2");
    const warnings = details.findAll("[data-warning]");
    expect(warnings.map((x) => x.attributes("data-warning"))).toEqual(["own_container_not_found", "config_files_comma", "something_new"]);
    expect(warnings[0]!.text()).toContain("non ha trovato il proprio container");
    expect(warnings[1]!.text()).toContain("shop");
    expect(warnings[2]!.text()).toContain("something_new");
    w.unmount();
  });

  it("explains that nothing was removed when another node runs on the same host", async () => {
    mockApi({
      "GET /nodes": [{ body: [REVOKED] }, { body: [] }],
      [`DELETE /nodes/${REVOKED.id}`]: {
        body: { id: REVOKED.id, name: REVOKED.name, removal_command: "docker rm -f ferryway-agent", agent_in_use: true },
      },
    });
    const { wrapper: w } = await mountAs(ADMIN);
    await w.get('[data-testid="delete-node-example-3"]').trigger("click");
    await w.get('[data-testid="typed-name"]').setValue("node-example-3");
    await submitForm(w, "typed-submit");
    await confirmStepUp(w, "333333");
    expect(w.get('[data-testid="removal-agent-in-use"]').text()).toContain("Nothing was removed");
    expect(w.find('[data-testid="command-text"]').exists()).toBe(false);
    w.unmount();
  });

  // 15 minutes of fake time run the dialog's 1 s countdown and the list's 5 s polling about
  // 1,000 times: 3.3 s alone on a loaded machine (load 15), over the 5 s default in the full
  // parallel run (16 Dec). The budget is the test's own cost, not a wait.
  it("hides an expired command and offers a new one", { timeout: 20_000 }, async () => {
    mockApi({ "GET /nodes": { body: [] }, "POST /nodes/enrollment": { body: ENROLLMENT } });
    const { wrapper: w } = await mountAs(ADMIN);
    await w.get('[data-testid="node-add"]').trigger("click");
    await w.get('[data-testid="node-name"]').setValue("node-example");
    await submitForm(w, "node-add-submit");
    await tick(15 * 60_000);
    expect(w.find('[data-testid="enrol-expired"]').exists()).toBe(true);
    expect(w.find('[data-testid="command-text"]').exists()).toBe(false);
    await w.get('[data-testid="enrol-renew"]').trigger("click");
    await flushPromises();
    expect((w.get('[data-testid="node-name"]').element as HTMLInputElement).value).toBe("node-example");
    w.unmount();
  });

  it("explains Docker problems with what to do", async () => {
    mockApi({
      "GET /nodes": {
        body: [
          { ...CONNECTED, docker_reachable: false, docker_error: "socket not reachable" },
          { ...LOST, name: "node-example-old", reachable: true, docker_version: "27.5.1", docker_outdated: true },
        ],
      },
    });
    const { wrapper: w } = await mountAs(ADMIN);
    const down = w.get('[data-testid="node-row-node-example"] [data-testid="docker-down"]').text();
    expect(down).toContain("Docker not answering");
    expect(down).toContain("socket not reachable");
    expect(down).toContain("Check that the Docker daemon is running");
    const old = w.get('[data-testid="node-row-node-example-old"] [data-testid="docker-outdated"]').text();
    expect(old).toContain("Docker Engine 28 or later");
    w.unmount();
  });

  it("explains a missing setup when adding a node", async () => {
    mockApi({
      "GET /nodes": { body: [] },
      "POST /nodes/enrollment": { status: 409, body: { detail: "missing", code: "not_configured" } },
    });
    const { wrapper: w } = await mountAs(ADMIN);
    await w.get('[data-testid="node-add"]').trigger("click");
    await w.get('[data-testid="node-name"]').setValue("node-example");
    await submitForm(w, "node-add-submit");
    expect(w.text()).toContain("Finish the setup of Ferryway");
    expect(w.text()).not.toContain("already exists");
    w.unmount();
  });

  it("explains a taken name inside the step-up dialog", async () => {
    mockApi({
      "GET /nodes": { body: [] },
      "POST /nodes/enrollment": { status: 409, body: { detail: "exists" } },
    });
    const { wrapper: w } = await mountAs(ADMIN);
    await w.get('[data-testid="node-add"]').trigger("click");
    await w.get('[data-testid="node-name"]').setValue("node-example");
    await submitForm(w, "node-add-submit");
    expect(w.text()).toContain("A node with this name already exists");
    w.unmount();
  });

  it("revokes a node after the typed name and a step-up code", async () => {
    const api = mockApi({
      "GET /nodes": [{ body: [CONNECTED] }, { body: [{ ...CONNECTED, status: "revoked" }] }],
      [`POST /nodes/${CONNECTED.id}/revoke`]: [
        STEP_UP_REFUSED,
        { body: { ...CONNECTED, status: "revoked", removal_command: "docker rm -f ferryway-agent" } },
      ],
    });
    const { wrapper: w } = await mountAs(ADMIN);
    await w.get('[data-testid="revoke-node-example"]').trigger("click");
    await w.get('[data-testid="typed-name"]').setValue("node-exampl");
    await submitForm(w, "typed-submit");
    expect(w.text()).toContain("The name does not match");
    expect(w.find('[data-testid="stepup-summary"]').exists()).toBe(false);

    await w.get('[data-testid="typed-name"]').setValue("node-example");
    await submitForm(w, "typed-submit");
    expect(w.get('[data-testid="stepup-summary"]').text()).toContain("Revoke the node node-example");
    await confirmStepUp(w, "111111");
    expect(w.text()).toContain("The code was not accepted");
    await confirmStepUp(w, "222222");

    const calls = api.find("POST", `/nodes/${CONNECTED.id}/revoke`);
    expect(calls).toHaveLength(2);
    expect(calls[1]!.body).toEqual({ name: "node-example" });
    expect(calls[1]!.headers["x-ferryway-totp"]).toBe("222222");
    expect(w.get('[data-testid="nodes-success"]').text()).toContain("node-example is revoked");
    expect(w.get('[data-testid="node-row-node-example"]').text()).toContain("Revoked");
    // The agent keeps retrying: the command that removes it is shown right away.
    expect(w.get('[data-testid="command-text"]').text()).toBe("docker rm -f ferryway-agent");
    expect(w.text()).toContain("node-example revoked");
    w.unmount();
  });

  it("deletes a Portainer-linked node and removes its agent container through Portainer", async () => {
    const linked = { ...REVOKED, portainer_instance_id: INSTANCE.id, portainer_endpoint_id: 2 };
    const api = mockApi({
      "GET /nodes": { body: [linked] },
      [`DELETE /nodes/${REVOKED.id}`]: [
        { body: { id: REVOKED.id, name: REVOKED.name, removal_command: "docker rm -f ferryway-agent", portainer_removed: true } },
        {
          body: {
            id: REVOKED.id,
            name: REVOKED.name,
            removal_command: "docker rm -f ferryway-agent",
            portainer_removed: false,
            portainer_error: "unreachable",
          },
        },
      ],
    });
    const { wrapper: w } = await mountAs(ADMIN);
    const remove = async () => {
      await w.get('[data-testid="delete-node-example-3"]').trigger("click");
      expect((w.get('[data-testid="delete-portainer"]').element as HTMLInputElement).checked).toBe(true);
      await w.get('[data-testid="typed-name"]').setValue("node-example-3");
      await submitForm(w, "typed-submit");
      await confirmStepUp(w, "333333");
    };
    await remove();
    expect(api.find("DELETE", `/nodes/${REVOKED.id}`)[0]!.body).toEqual({ name: "node-example-3", remove_through_portainer: true });
    expect(w.get('[data-testid="nodes-success"]').text()).toContain("removed through Portainer");
    expect(w.find('[data-testid="command-text"]').exists()).toBe(false);

    // Portainer failed: the manual command is shown with the reason to use it.
    await remove();
    expect(w.get('[data-testid="removal-portainer-failed"]').text()).toContain("Portainer could not remove the agent container");
    expect(w.get('[data-testid="command-text"]').text()).toBe("docker rm -f ferryway-agent");
    w.unmount();
  });

  it("deletes a revoked node and shows the command to remove the agent", async () => {
    const api = mockApi({
      "GET /nodes": [{ body: [REVOKED] }, { body: [] }],
      [`DELETE /nodes/${REVOKED.id}`]: { body: { id: REVOKED.id, name: REVOKED.name, removal_command: "docker rm -f ferryway-agent" } },
    });
    const { wrapper: w } = await mountAs(ADMIN, "it");
    await w.get('[data-testid="delete-node-example-3"]').trigger("click");
    await w.get('[data-testid="typed-name"]').setValue("node-example-3");
    await submitForm(w, "typed-submit");
    await confirmStepUp(w, "333333");
    expect(api.find("DELETE", `/nodes/${REVOKED.id}`)[0]!.body).toEqual({ name: "node-example-3" });
    expect(w.get('[data-testid="command-text"]').text()).toBe("docker rm -f ferryway-agent");
    expect(w.text()).toContain("node-example-3 è stato eliminato");
    w.unmount();
  });
});

describe("node helpers", () => {
  it("maps the central's node error codes to their messages", () => {
    // Codes of NodeError (central/src/ferryway_central/nodes, api/nodes.py).
    expect(errorKey(new ApiError(409, "name_taken"))).toBe("errors.nodeNameTaken");
    expect(errorKey(new ApiError(422, "name_invalid"))).toBe("errors.nodeNameFormat");
    expect(errorKey(new ApiError(422, "name_mismatch"))).toBe("errors.nodeNameMismatch");
    expect(errorKey(new ApiError(409, "not_revoked"))).toBe("errors.nodeNotRevoked");
    expect(errorKey(new ApiError(409, "not_configured"), "createNode")).toBe("errors.nodeSetupMissing");
    expect(errorKey(new ApiError(409, "already_revoked"), "revokeNode")).toBe("errors.nodeAlreadyRevoked");
  });

  it("compares node names exactly, like the central", () => {
    expect(sameNodeName("node-a", "node-a")).toBe(true);
    expect(sameNodeName("Node-A", "node-a")).toBe(false);
    expect(dockerOutdated({ ...CONNECTED, docker_outdated: true })).toBe(true);
    expect(dockerOutdated({ ...CONNECTED, status: "revoked", docker_outdated: true })).toBe(false);
  });

  it("falls back to the full lifetime when the browser clock disagrees", () => {
    const now = T0;
    expect(enrollmentDeadline(new Date(now + 10 * 60_000).toISOString(), now)).toBe(now + 10 * 60_000);
    expect(enrollmentDeadline(new Date(now + 60 * 60_000).toISOString(), now)).toBe(now + 15 * 60_000);
    expect(enrollmentDeadline(new Date(now - 60_000).toISOString(), now)).toBe(now + 15 * 60_000);
    expect(enrollmentDeadline("not a date", now)).toBe(now + 15 * 60_000);
  });

  it("formats the countdown and derives the state", () => {
    expect(formatCountdown(15 * 60_000)).toBe("15:00");
    expect(formatCountdown(61_500)).toBe("1:02");
    expect(formatCountdown(-5)).toBe("0:00");
    expect(nodeState({ ...CONNECTED, reachable: undefined, connected: true })).toBe("connected");
    expect(nodeState({ ...CONNECTED, reachable: false })).toBe("unreachable");
    expect(nodeState(REVOKED)).toBe("revoked");
  });
});
