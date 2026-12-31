import { flushPromises, type VueWrapper } from "@vue/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import { useAuthStore } from "@/stores/auth";
import ProtectionView from "@/views/ProtectionView.vue";
import SetupView from "@/views/SetupView.vue";
import { ADMIN, mockApi, mountApp, OBSERVER } from "./helpers";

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

    // The key is masked until the user asks to see it.
    expect(w.get('[data-testid="restore-key"]').attributes("type")).toBe("password");
    await w.get('[data-testid="restore-key-toggle"]').trigger("click");
    expect(w.get('[data-testid="restore-key"]').attributes("type")).toBe("text");
    await w.get('[data-testid="restore-key-toggle"]').trigger("click");
    expect(w.get('[data-testid="restore-key"]').attributes("type")).toBe("password");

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
    // The address comes back with the catalog: the agents need no new installation command.
    expect(done).toContain("same address and agent port as before");
    expect(done).not.toContain("If the address changed");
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

const COPY_STATE = {
  state: {
    last_attempt_at: "2026-12-10T08:00:00+00:00",
    last_reason: "config_change",
    last_error: null,
    targets: {
      "dest-1": {
        label: "NAS example",
        location: "local:/mnt/nas/ferryway/catalog",
        ok: true,
        at: "2026-12-10T08:00:00+00:00",
        last_success_at: "2026-12-10T08:00:00+00:00",
        snapshot_id: SNAPSHOT,
        error: null,
        code: null,
      },
      "dest-2": {
        label: "Offsite example",
        location: "local:/mnt/offsite/ferryway/catalog",
        ok: false,
        at: "2026-12-10T08:00:00+00:00",
        last_success_at: "2026-12-09T08:00:00+00:00",
        snapshot_id: SNAPSHOT,
        error: "the catalog repository is missing at this destination",
        code: "catalog_not_found",
      },
    },
  },
  pending: false,
  keep: 30,
};

async function mountSettings(user: typeof ADMIN | typeof OBSERVER, locale: "en" | "it" = "en") {
  const ctx = await mountApp(ProtectionView, { path: "/protection", locale });
  useAuthStore().setUser(user);
  await flushPromises();
  return ctx;
}

describe("settings: catalog copy", () => {
  it("shows each destination, copies now, recreates a vanished copy and compares again", async () => {
    const api = mockApi({
      "GET /portainer-instances": { body: [] },
      "GET /recovery/catalog": { body: COPY_STATE },
      "GET /recovery/report": { body: { report: null } },
      "POST /recovery/catalog/copy": [
        { body: { results: [{ key: "dest-1", label: "NAS example", ok: true, skipped: true, snapshot_id: SNAPSHOT, error: null, code: null }, { key: "dest-2", label: "Offsite example", ok: false, skipped: false, snapshot_id: null, error: "x", code: "catalog_not_found" }] } },
        { body: { results: [{ key: "dest-2", label: "Offsite example", ok: true, skipped: false, snapshot_id: SNAPSHOT, error: null, code: null }] } },
      ],
      "POST /recovery/compare": { body: { report: REPORT } },
    });
    const { wrapper: w } = await mountSettings(ADMIN);
    const panel = () => w.get('[data-testid="catalog-panel"]');
    expect(w.get('[data-testid="catalog-target-dest-1"]').text()).toContain("Up to date");
    const failing = w.get('[data-testid="catalog-target-dest-2"]').text();
    expect(failing).toContain("Failing");
    expect(failing).toContain("missing at this destination although it was written there before");
    expect(panel().text()).toContain("not been compared");

    await w.get('[data-testid="catalog-copy"]').trigger("click");
    await flushPromises();
    expect(api.find("POST", "/recovery/catalog/copy")[0]?.body).toBeUndefined();
    expect(w.get('[data-testid="catalog-message"]').text()).toContain("failed on 1 of 2 destinations");

    await w.get('[data-testid="catalog-recreate"]').trigger("click");
    await flushPromises();
    expect(api.find("POST", "/recovery/catalog/copy")[1]?.body).toEqual({ recreate: "dest-2" });

    await w.get('[data-testid="catalog-compare"]').trigger("click");
    await flushPromises();
    expect(w.get('[data-testid="catalog-differences"]').text()).toContain("A repository does not open with the master key.");
    w.unmount();
  });

  it("says when there is no destination yet, in Italian too", async () => {
    mockApi({
      "GET /portainer-instances": { body: [] },
      "GET /recovery/catalog": { body: { state: {}, pending: false, keep: 30 } },
      "GET /recovery/report": { body: { report: null } },
    });
    const { wrapper: w } = await mountSettings(ADMIN, "it");
    expect(w.get('[data-testid="catalog-no-targets"]').text()).toContain("nessuna destinazione");
    w.unmount();
  });

  it("says no copy was written yet while the first one is scheduled", async () => {
    mockApi({
      "GET /portainer-instances": { body: [] },
      "GET /recovery/catalog": { body: { state: {}, pending: true, keep: 30 } },
      "GET /recovery/report": { body: { report: null } },
    });
    const { wrapper: w } = await mountSettings(ADMIN, "it");
    const text = w.get('[data-testid="catalog-no-targets"]').text();
    expect(text).toContain("Non è ancora stata scritta nessuna copia del catalogo.");
    expect(text).not.toContain("nessuna destinazione");
    w.unmount();
  });

  it("is not shown to observers", async () => {
    const api = mockApi({ "GET /portainer-instances": { body: [] } });
    const { wrapper: w } = await mountSettings(OBSERVER);
    expect(w.find('[data-testid="catalog-panel"]').exists()).toBe(false);
    expect(api.find("GET", "/recovery/catalog")).toHaveLength(0);
    w.unmount();
  });
});
