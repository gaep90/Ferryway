import { flushPromises, type VueWrapper } from "@vue/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import SetupView from "@/views/SetupView.vue";
import { mockApi, mountApp } from "./helpers";

// Obviously fake values.
const SETUP_CODE = "TEST-SETU-PCOD-E000";
const MASTER_KEY = "AAAA-BBBB-CCCC-DDDD-EEEE-FFFF-GGGG-HHHH-IIII-JJJJ-KKKK-LLLL-MMMM";
const SNAPSHOT = "a".repeat(64);
const FOUND = {
  snapshot_id: SNAPSHOT,
  created_at: "2026-12-09T22:14:00+00:00",
  snapshot_time: "2026-12-09T22:14:01+00:00",
  schema_revision: "0003",
  ferryway_version: "0.1.0",
  format_version: 1,
  counts: { users: 2, nodes: 3, stacks: 12 },
  versions: 30,
  compatible: true,
  reason: null,
};
const REPORT = {
  created_at: "2026-12-10T08:00:00+00:00",
  catalog_snapshot: SNAPSHOT,
  catalog_created_at: FOUND.created_at,
  catalog_checked: false,
  expected_repositories: null,
  destinations: [{ label: "local", checked: true, repositories: 4, readable: 3 }],
  differences: [
    { kind: "repository_unreadable", repository_id: "0190f1a2-0000-7000-8000-00000000abcd", destination: "local", count: null, examples: [], message: null },
  ],
};

async function type(w: VueWrapper, testid: string, value: string) {
  await w.get(`[data-testid="${testid}"]`).setValue(value);
}
const title = (w: VueWrapper) => w.get('[data-testid="step-title"]').text();

async function openRestore(w: VueWrapper) {
  await type(w, "setup-code", SETUP_CODE.toLowerCase());
  await w.get('[data-testid="restore-start"]').trigger("click");
  await flushPromises();
}

afterEach(() => vi.unstubAllGlobals());

describe("restore an existing installation", () => {
  it("needs the setup code before it opens", async () => {
    mockApi({ "GET /setup/status": { body: { mode: "setup", step: "admin" } } });
    const { wrapper: w } = await mountApp(SetupView, { path: "/setup" });
    await w.get('[data-testid="restore-start"]').trigger("click");
    await flushPromises();
    expect(title(w)).toBe("Setup code");
    expect(w.text()).toContain("Enter the setup code first");
  });

  it("finds the newest catalog, restores it and shows the comparison", async () => {
    const api = mockApi({
      "GET /setup/status": { body: { mode: "setup", step: "admin" } },
      "GET /setup/restore/kinds": { body: { kinds: ["local"] } },
      "POST /setup/restore/inspect": { body: FOUND },
      "POST /setup/restore/apply": { body: { mode: "ready", ca_fingerprint: "ab".repeat(32), report: REPORT } },
    });
    const { wrapper: w, router } = await mountApp(SetupView, { path: "/setup" });
    await openRestore(w);
    expect(title(w)).toBe("Restore an existing installation");

    // Client-side checks first: nothing is sent.
    await type(w, "restore-key", "too-short");
    await type(w, "restore-path", "relative/dir");
    await w.get("form").trigger("submit");
    await flushPromises();
    expect(w.text()).toContain("The master key has 52 letters and digits");
    expect(w.text()).toContain("Enter an absolute path");
    expect(api.find("POST", "/setup/restore/inspect")).toHaveLength(0);

    await type(w, "restore-key", MASTER_KEY.toLowerCase());
    await type(w, "restore-path", "/mnt/backup");
    await w.get("form").trigger("submit");
    await flushPromises();
    const [inspect] = api.find("POST", "/setup/restore/inspect");
    expect(inspect?.headers["x-setup-code"]).toBe(SETUP_CODE);
    expect(inspect?.body).toEqual({
      master_key: MASTER_KEY.toLowerCase(),
      destination: { kind: "local", params: { path: "/mnt/backup" }, root: "ferryway" },
    });
    const found = w.get('[data-testid="restore-found"]').text();
    expect(found).toContain("2 users, 3 nodes, 12 stacks");
    expect(found).toContain("0.1.0");

    await w.get('[data-testid="restore-apply"]').trigger("click");
    await flushPromises();
    const [apply] = api.find("POST", "/setup/restore/apply");
    expect(apply?.body).toMatchObject({ snapshot_id: SNAPSHOT, master_key: MASTER_KEY.toLowerCase() });
    const done = w.get('[data-testid="restore-done"]').text();
    expect(done).toContain("Installation restored");
    expect(done).toContain("local: 4 repositories found, 3 open with the master key.");
    expect(done).toContain("A repository does not open with the master key.");
    expect(done).not.toContain(MASTER_KEY);
    expect(w.html()).not.toContain(MASTER_KEY.toLowerCase());

    await w.get('[data-testid="restore-sign-in"]').trigger("click");
    await flushPromises();
    expect(router.currentRoute.value.name).toBe("login");
  });

  it("explains each refusal of the central in the user's language", async () => {
    mockApi({
      "GET /setup/status": { body: { mode: "setup", step: "admin" } },
      "GET /setup/restore/kinds": { body: { kinds: ["local"] } },
      "POST /setup/restore/inspect": [
        { status: 422, body: { detail: "x", code: "master_key_wrong" } },
        { status: 404, body: { detail: "x", code: "catalog_not_found" } },
      ],
    });
    const { wrapper: w } = await mountApp(SetupView, { path: "/setup", locale: "it" });
    await openRestore(w);
    await type(w, "restore-key", MASTER_KEY);
    await type(w, "restore-path", "/mnt/backup");
    await w.get("form").trigger("submit");
    await flushPromises();
    expect(w.get('[data-testid="restore-error"]').text()).toContain("non apre il catalogo");
    await w.get("form").trigger("submit");
    await flushPromises();
    expect(w.get('[data-testid="restore-error"]').text()).toContain("nessuna copia del catalogo");
  });

  it("refuses a catalog from a newer Ferryway without offering the restore", async () => {
    mockApi({
      "GET /setup/status": { body: { mode: "setup", step: "admin" } },
      "GET /setup/restore/kinds": { body: { kinds: ["local"] } },
      "POST /setup/restore/inspect": { body: { ...FOUND, compatible: false, reason: "catalog_too_new" } },
    });
    const { wrapper: w } = await mountApp(SetupView, { path: "/setup" });
    await openRestore(w);
    await type(w, "restore-key", MASTER_KEY);
    await type(w, "restore-path", "/mnt/backup");
    await w.get("form").trigger("submit");
    await flushPromises();
    expect(w.get('[data-testid="restore-incompatible"]').text()).toContain("newer Ferryway");
    expect(w.find('[data-testid="restore-apply"]').exists()).toBe(false);
  });

  it("goes back to the setup code when the code is refused", async () => {
    mockApi({
      "GET /setup/status": { body: { mode: "setup", step: "admin" } },
      "GET /setup/restore/kinds": { body: { kinds: ["local"] } },
      "POST /setup/restore/inspect": { status: 401, body: { detail: "x", code: "setup_code_wrong" } },
    });
    const { wrapper: w } = await mountApp(SetupView, { path: "/setup" });
    await openRestore(w);
    await type(w, "restore-key", MASTER_KEY);
    await type(w, "restore-path", "/mnt/backup");
    await w.get("form").trigger("submit");
    await flushPromises();
    expect(title(w)).toBe("Setup code");
    expect(w.text()).toContain("Setup code not accepted");
  });
});
