import { flushPromises, type VueWrapper } from "@vue/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { StackDetail } from "@/api/types";
import { saveBlob } from "@/lib/download";
import { useAuthStore } from "@/stores/auth";
import StackDetailView from "@/views/StackDetailView.vue";
import { ADMIN, mockApi, mountApp, OBSERVER, STEP_UP_REFUSED } from "./helpers";
import { COMPOSE_DETAIL, SINGLE_DETAIL } from "./stack-fixtures";

vi.mock("@/lib/download", () => ({ saveBlob: vi.fn() }));

const T0 = Date.parse("2026-12-10T10:00:00Z");
const ID = COMPOSE_DETAIL.id;
const BASE = `/stacks/${ID}`;

// Invented secrets: the masked endpoints never return them; only reveal does.
const PLANTED = "fake-db-password-4711";
const MASKED = {
  version: 2,
  source: "compose_files",
  parts: [
    { name: "/srv/app-example/compose.yaml", role: "compose", content: "services:\n  db:\n    environment:\n      POSTGRES_PASSWORD: «hidden:1a2b3c4d»\n" },
    { name: "/srv/app-example/.env", role: "dotenv", content: "DB_PASSWORD=«hidden:1a2b3c4d»\n" },
    { name: "docker", content: '{"Name": "app-example-db-1"}' },
  ],
};
const CLEAR = {
  ...MASKED,
  parts: [{ name: "/srv/app-example/.env", role: "dotenv", content: `DB_PASSWORD=${PLANTED}\n` }],
};
const VERSIONS = [
  { version: 1, source: "compose_files", drift: "none", size_bytes: 2000, created_at: "2026-12-08T10:00:00Z" },
  { version: 2, source: "compose_files", drift: "newer", size_bytes: 3000, created_at: "2026-12-10T09:00:00Z" },
];
const DIFF = {
  version: 2,
  against: 1,
  parts: [
    {
      name: "/srv/app-example/.env",
      diff: "--- v1\n+++ v2\n@@ -1 +1 @@\n-DB_PASSWORD=«hidden:00aa11bb»\n+DB_PASSWORD=«hidden:1a2b3c4d»",
    },
    { name: "docker", diff: "" },
  ],
};

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval", "Date"], now: T0 });
  vi.mocked(saveBlob).mockClear();
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

function detailApi(stack: StackDetail = COMPOSE_DETAIL, extra: Record<string, unknown> = {}) {
  return mockApi({ [`GET /stacks/${stack.id}`]: { body: stack }, ...(extra as object) });
}

async function mountAs(user: typeof ADMIN | typeof OBSERVER, stack: StackDetail = COMPOSE_DETAIL, locale: "en" | "it" = "en") {
  const ctx = await mountApp(StackDetailView, { path: `/stacks/${stack.id}`, locale });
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

describe("stack page: components", () => {
  it("lists every component; volumes, folders and images have the include switch, the rest has none", async () => {
    detailApi();
    const { wrapper: w } = await mountAs(ADMIN);
    expect(w.get('[data-testid="stack-name"]').text()).toBe("app-example");
    expect(w.get('[data-testid="stack-kind"]').text()).toBe("Compose project");
    expect(w.text()).toContain("On node node-example");

    const web = w.get('[data-testid="component-container-app-example-web-1"]');
    expect(web.text()).toContain("Running");
    expect(web.text()).toContain("Healthy");
    expect(web.text()).toContain("Service web");
    expect(web.text()).toContain("Restart: unless-stopped");
    expect(web.find('[role="switch"]').exists()).toBe(false);
    expect(web.get('[data-testid="always-saved"]').text()).toBe("Saved with the definition");
    expect(w.get('[data-testid="component-container-app-example-db-1"]').text()).toContain("No health check");

    const oneOff = w.get('[data-testid="component-container-app-example-web-run-1a2b"]');
    expect(oneOff.classes()).toContain("opacity-60");
    expect(oneOff.get('[data-testid="one-off"]').text()).toContain("One-off run");

    const vol = w.get('[data-testid="component-volume-app-example_data"]');
    expect(vol.get('[role="switch"]').attributes("aria-checked")).toBe("true");
    expect(vol.text()).toContain("Included");
    expect(vol.text()).toContain("Mounted at /var/lib/postgresql/data");

    const cifs = w.get('[data-testid="component-volume-app-example_share"]');
    expect(cifs.find('[role="switch"]').exists()).toBe(false);
    expect(cifs.get('[data-testid="locked"]').text()).toBe("Network volume: not copied, recreated from the definition");
    expect(cifs.text()).toContain("CIFS/SMB");

    const bind = w.get('[data-testid="component-bind-/srv/app-example/config"]');
    expect(bind.get('[role="switch"]').attributes("aria-checked")).toBe("false");
    expect(bind.text()).toContain("Left out");
    expect(bind.text()).toContain("read-only");
    expect(w.get('[data-testid="component-bind-/run/docker.sock"] [data-testid="locked"]').text()).toBe(
      "System folder: never backed up",
    );

    const img = w.get('[data-testid="component-image-postgres:17"]');
    expect(img.get('[role="switch"]').attributes("aria-checked")).toBe("true");
    expect(img.get('[data-testid="image-origin"]').text()).toContain("Pulled from a registry");

    const net = w.get('[data-testid="component-network-app-example_default"]');
    expect(net.find('[role="switch"]').exists()).toBe(false);
    expect(net.text()).toContain("Saved with the definition");
    w.unmount();
  });

  it("leaves a volume out and includes a folder again (back to the default)", async () => {
    const api = detailApi(COMPOSE_DETAIL, {
      [`PATCH ${BASE}/components/cmp-vol`]: { body: { ...COMPOSE_DETAIL.components[3], included: false, included_override: false } },
      [`PATCH ${BASE}/components/cmp-bind`]: { status: 204 },
      [`PATCH ${BASE}/components/cmp-img`]: { body: { ...COMPOSE_DETAIL.components[7], included: false, included_override: false } },
    });
    const { wrapper: w } = await mountAs(ADMIN);

    await w.get('[data-testid="component-volume-app-example_data"] [role="switch"]').trigger("click");
    await flushPromises();
    expect(api.find("PATCH", `${BASE}/components/cmp-vol`)[0]!.body).toEqual({ included: false });
    expect(w.get('[data-testid="component-volume-app-example_data"] [role="switch"]').attributes("aria-checked")).toBe("false");

    await w.get('[data-testid="component-bind-/srv/app-example/config"] [role="switch"]').trigger("click");
    await flushPromises();
    expect(api.find("PATCH", `${BASE}/components/cmp-bind`)[0]!.body).toEqual({ included: null });
    expect(w.get('[data-testid="component-bind-/srv/app-example/config"] [role="switch"]').attributes("aria-checked")).toBe("true");

    // Images have the same choice (owner decision of 10 Dec).
    await w.get('[data-testid="component-image-postgres:17"] [role="switch"]').trigger("click");
    await flushPromises();
    expect(api.find("PATCH", `${BASE}/components/cmp-img`)[0]!.body).toEqual({ included: false });
    w.unmount();
  });

  it("explains a refused change instead of a generic conflict", async () => {
    detailApi(COMPOSE_DETAIL, { [`PATCH ${BASE}/components/cmp-vol`]: { status: 409, body: { detail: "locked" } } });
    const { wrapper: w } = await mountAs(ADMIN);
    await w.get('[data-testid="component-volume-app-example_data"] [role="switch"]').trigger("click");
    await flushPromises();
    const row = w.get('[data-testid="component-volume-app-example_data"]');
    expect(row.text()).toContain("This item cannot be included");
    expect(row.get('[role="switch"]').attributes("aria-checked")).toBe("true");
    w.unmount();
  });

  it("treats a standalone container as a unit of its own, with the same choices", async () => {
    detailApi(SINGLE_DETAIL);
    const { wrapper: w } = await mountAs(ADMIN, SINGLE_DETAIL, "it");
    expect(w.get('[data-testid="stack-kind"]').text()).toBe("Container");
    expect(w.text()).toContain("Cosa usa questo container");
    expect(w.get('[data-testid="drift-text"]').text()).toContain("container singolo");
    expect(w.find('[data-testid="drift-todo"]').exists()).toBe(false);
    expect(w.find('[data-testid="component-volume-tool-example-data"] [role="switch"]').exists()).toBe(true);
    expect(w.find('[data-testid="component-image-tool-example:3"] [role="switch"]').exists()).toBe(true);
    expect(w.get('[data-testid="component-image-tool-example:3"]').text()).toContain("Costruita in locale");
    w.unmount();
  });
});

describe("stack page: definition state and roles", () => {
  it("explains a definition newer than the containers, with flags and warnings, also to observers", async () => {
    const stack: StackDetail = {
      ...COMPOSE_DETAIL,
      definition_drift: "newer",
      definition_flags: {
        working_dir_mixed: true,
        warnings: ["compose_version_differs", "built_locally:web", "future_code", "free text with spaces"],
      },
    };
    const api = detailApi(stack);
    const { wrapper: w } = await mountAs(OBSERVER, stack);
    const drift = w.get('[data-testid="drift-explanation"]');
    expect(drift.get('[data-testid="drift"]').text()).toBe("Files newer than containers");
    expect(drift.get('[data-testid="drift-text"]').text()).toContain("differ from what the containers run");
    expect(drift.get('[data-testid="drift-todo"]').text()).toContain("docker compose up -d");
    expect(drift.get('[data-flag="working_dir_mixed"]').text()).toContain("started from different folders");
    expect(drift.get('[data-warning="compose_version_differs"]').text()).toContain("another major version of Compose");
    expect(drift.get('[data-warning="built_locally"]').text()).toContain("built locally");
    expect(drift.get('[data-warning="built_locally"] [data-testid="warning-detail"]').text()).toBe("web");
    expect(drift.get('[data-warning="future_code"]').text()).toBe("Warning: future_code");
    expect(drift.text()).not.toContain("free text with spaces");

    // Observers: no definition tab, no definition request, no switches.
    expect(w.find('[data-testid="tab-definition"]').exists()).toBe(false);
    expect(w.find('[role="switch"]').exists()).toBe(false);
    expect(w.get('[data-testid="component-volume-app-example_data"] [data-testid="included-state"]').text()).toBe("Included");
    await w.get('[data-testid="tab-settings"]').trigger("click");
    expect(w.text()).toContain("Only administrators can change this.");
    expect(w.find('[data-testid="database-yes"]').exists()).toBe(false);
    expect(api.calls.some((c) => c.path.includes("/definitions"))).toBe(false);
    w.unmount();
  });

  it("tells how to fix a moved definition, in Italian", async () => {
    const stack: StackDetail = { ...COMPOSE_DETAIL, definition_drift: "moved", definition_flags: {} };
    detailApi(stack);
    const { wrapper: w } = await mountAs(ADMIN, stack, "it");
    const drift = w.get('[data-testid="drift-explanation"]');
    expect(drift.get('[data-testid="drift"]').text()).toBe("File Compose non trovato sul nodo");
    expect(drift.get('[data-testid="drift-todo"]').text()).toContain("dalla nuova cartella");
    w.unmount();
  });

  it("waits for Portainer instead of an error when Portainer keeps the files", async () => {
    const stack: StackDetail = { ...COMPOSE_DETAIL, definition_drift: "moved", definition_flags: { portainer_hint: true } };
    detailApi(stack);
    const { wrapper: w } = await mountAs(ADMIN, stack, "it");
    const drift = w.get('[data-testid="drift-explanation"]');
    expect(drift.get('[data-testid="drift"]').text()).toBe("In attesa di Portainer");
    expect(drift.get('[data-testid="drift-todo"]').text()).toContain("pagina Portainer");
    expect(drift.find('[data-flag="portainer_hint"]').exists()).toBe(false); // said once
    w.unmount();
  });

  it("puts the mark back on the valid choice when a change is refused", async () => {
    detailApi(COMPOSE_DETAIL, { [`PATCH ${BASE}`]: { status: 500, body: {} } });
    const { wrapper: w } = await mountAs(ADMIN);
    await w.get('[data-testid="tab-settings"]').trigger("click");
    await w.get('[data-testid="database-no"]').setValue(true);
    await flushPromises();
    expect((w.get('[data-testid="database-auto"]').element as HTMLInputElement).checked).toBe(true);
    w.unmount();
  });

  it("sets the database flag and resets it to automatic", async () => {
    const api = detailApi(COMPOSE_DETAIL, { [`PATCH ${BASE}`]: { status: 204 } });
    const { wrapper: w } = await mountAs(ADMIN);
    await w.get('[data-testid="tab-settings"]').trigger("click");
    expect(w.get('[data-testid="database-detected"]').text()).toBe("Detected automatically: yes");
    expect((w.get('[data-testid="database-auto"]').element as HTMLInputElement).checked).toBe(true);

    await w.get('[data-testid="database-no"]').setValue(true);
    await flushPromises();
    expect(api.find("PATCH", BASE)[0]!.body).toEqual({ has_database: false });
    expect(w.get('[data-testid="database-effective"]').text()).toBe("no");

    await w.get('[data-testid="database-reset"]').trigger("click");
    await flushPromises();
    expect(api.find("PATCH", BASE)[1]!.body).toEqual({ has_database: null });
    expect(w.get('[data-testid="database-effective"]').text()).toBe("yes");
    expect(w.find('[data-testid="database-reset"]').exists()).toBe(false);
    w.unmount();
  });

  it("removes a missing stack after the typed name", async () => {
    const stack: StackDetail = { ...COMPOSE_DETAIL, status: "missing" };
    const api = detailApi(stack, { [`DELETE ${BASE}`]: { status: 204 }, "GET /stacks": { body: [] }, "GET /nodes": { body: [] } });
    const { wrapper: w, router } = await mountAs(ADMIN, stack);
    expect(w.get('[data-testid="stack-missing"]').text()).toContain("No longer on the node");
    await w.get('[data-testid="stack-remove"]').trigger("click");
    await w.get('[data-testid="typed-name"]').setValue("app-exampl");
    await submitForm(w, "typed-submit");
    expect(w.text()).toContain("The name does not match. Type app-example exactly.");
    await w.get('[data-testid="typed-name"]').setValue("app-example");
    await submitForm(w, "typed-submit");
    expect(api.find("DELETE", BASE)[0]!.body).toEqual({ name: "app-example" });
    expect(router.currentRoute.value.name).toBe("stacks");
    w.unmount();
  });
});

describe("stack page: saved definitions (administrators)", () => {
  async function openDefinition(extra: Record<string, unknown> = {}, stack: StackDetail = COMPOSE_DETAIL) {
    const api = detailApi(stack, { [`GET ${BASE}/definitions`]: { body: VERSIONS }, ...extra });
    const ctx = await mountAs(ADMIN, stack);
    await ctx.wrapper.get('[data-testid="tab-definition"]').trigger("click");
    await flushPromises();
    return { api, ...ctx };
  }

  it("lists versions, shows a masked version and the masked diff between two versions", async () => {
    const { wrapper: w, api } = await openDefinition({
      [`GET ${BASE}/definitions/2`]: { body: MASKED },
      [`GET ${BASE}/definitions/2/diff`]: { body: DIFF },
    });
    expect(w.get('[data-testid="definition-source"]').text()).toBe("Compose files on the node");
    const rows = w.findAll('[data-testid="versions-table"] tbody tr');
    expect(rows.map((r) => r.attributes("data-testid"))).toEqual(["version-2", "version-1"]);
    expect(rows[0]!.text()).toContain("Files newer than containers");
    expect(rows[0]!.text()).toContain("3 kB");
    expect(w.find('[data-testid="compare-1"]').exists()).toBe(false);

    await w.get('[data-testid="view-2"]').trigger("click");
    await flushPromises();
    const view = w.get('[data-testid="shown-view"]');
    expect(view.text()).toContain("Version 2, secrets hidden");
    expect(view.text()).toContain("/srv/app-example/.env");
    expect(view.text()).toContain("Configuration read from Docker");
    expect(view.text()).toContain("«hidden:1a2b3c4d»");

    await w.get('[data-testid="compare-2"]').trigger("click");
    await flushPromises();
    expect(api.find("GET", `${BASE}/definitions/2/diff`)[0]!.query.get("against")).toBe("1");
    const diff = w.get('[data-testid="shown-diff"]');
    expect(diff.text()).toContain("Changes from version 1 to version 2, secrets hidden");
    expect(diff.find('[data-line="del"]').text()).toBe("-DB_PASSWORD=«hidden:00aa11bb»");
    expect(diff.find('[data-line="add"]').text()).toBe("+DB_PASSWORD=«hidden:1a2b3c4d»");
    expect(diff.text()).toContain("No changes in this part.");
    expect(w.text()).not.toContain(PLANTED);
    w.unmount();
  });

  it("shows a version in clear only after step-up, and forgets it when the tab is left", async () => {
    const { wrapper: w, api } = await openDefinition({
      [`POST ${BASE}/definitions/2/reveal`]: [STEP_UP_REFUSED, { body: CLEAR }],
    });
    await w.get('[data-testid="reveal-2"]').trigger("click");
    expect(w.get('[data-testid="stepup-summary"]').text()).toContain("recorded in the audit log");
    await confirmStepUp(w, "111111");
    expect(w.text()).toContain("The code was not accepted");
    expect(w.text()).not.toContain(PLANTED);
    await confirmStepUp(w, "222222");
    const reveal = api.find("POST", `${BASE}/definitions/2/reveal`);
    expect(reveal.map((c) => c.headers["x-ferryway-totp"])).toEqual(["111111", "222222"]);
    expect(w.get('[data-testid="revealed-text"]').text()).toContain(PLANTED);
    expect(w.text()).toContain("Passwords and keys are visible");

    await w.get('[data-testid="tab-components"]').trigger("click");
    await flushPromises();
    expect(w.html()).not.toContain(PLANTED);
    await w.get('[data-testid="tab-definition"]').trigger("click");
    await flushPromises();
    expect(w.find('[data-testid="shown-clear"]').exists()).toBe(false);
    expect(w.html()).not.toContain(PLANTED);
    w.unmount();
  });

  it("hides the content in clear on request", async () => {
    const { wrapper: w } = await openDefinition({ [`POST ${BASE}/definitions/1/reveal`]: { body: CLEAR } });
    await w.get('[data-testid="reveal-1"]').trigger("click");
    await confirmStepUp(w, "123456");
    expect(w.html()).toContain(PLANTED);
    await w.get('[data-testid="shown-hide"]').trigger("click");
    expect(w.html()).not.toContain(PLANTED);
    w.unmount();
  });

  it("downloads a version after step-up", async () => {
    const { wrapper: w, api } = await openDefinition({ [`POST ${BASE}/definitions/2/download`]: { body: "zip" } });
    await w.get('[data-testid="download-2"]').trigger("click");
    await confirmStepUp(w, "123456");
    expect(api.find("POST", `${BASE}/definitions/2/download`)[0]!.headers["x-ferryway-totp"]).toBe("123456");
    expect(saveBlob).toHaveBeenCalledWith(expect.any(Blob), "app-example-definition-v2.zip");
    w.unmount();
  });

  it("reads the definition now and follows the operation until it ends", async () => {
    const { wrapper: w, api } = await openDefinition({
      [`POST ${BASE}/definition/read`]: { status: 202, body: { operation_id: "op-7" } },
      "GET /operations/op-7": [
        { body: { id: "op-7", type: "definition.read", status: "running" } },
        { body: { id: "op-7", type: "definition.read", status: "succeeded" } },
      ],
    });
    const listed = () => api.find("GET", `${BASE}/definitions`).length;
    expect(listed()).toBe(1);
    await w.get('[data-testid="definition-read"]').trigger("click");
    await flushPromises();
    expect(w.text()).toContain("Reading the definition…");
    await vi.advanceTimersByTimeAsync(2000);
    await flushPromises();
    expect(w.get('[data-testid="definition-read-result"]').text()).toBe("Definition read.");
    expect(listed()).toBe(2);
    w.unmount();
  });

  it("says when the agent is too old for a definition read", async () => {
    const { wrapper: w } = await openDefinition({
      [`POST ${BASE}/definition/read`]: { status: 202, body: { operation_id: "op-8" } },
      "GET /operations/op-8": { body: { id: "op-8", type: "definition.read", status: "failed", detail: "agent_outdated" } },
    });
    await w.get('[data-testid="definition-read"]').trigger("click");
    await flushPromises();
    expect(w.get('[data-testid="definition-read-result"]').text()).toContain("The agent on this node is too old");
    w.unmount();
  });

  it("stops following the operation when the tab is left", async () => {
    const { wrapper: w, api } = await openDefinition({
      [`POST ${BASE}/definition/read`]: { status: 202, body: { operation_id: "op-9" } },
      "GET /operations/op-9": { body: { id: "op-9", type: "definition.read", status: "running" } },
    });
    await w.get('[data-testid="definition-read"]').trigger("click");
    await flushPromises();
    await w.get('[data-testid="tab-components"]').trigger("click");
    const polled = api.find("GET", "/operations/op-9").length;
    await vi.advanceTimersByTimeAsync(10_000);
    expect(api.find("GET", "/operations/op-9").length).toBe(polled);
    w.unmount();
  });
});
