import { flushPromises, mount, type VueWrapper } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Destination, TestResult } from "@/api/destinations";
import StackDestination from "@/components/destinations/StackDestination.vue";
import { createAppI18n } from "@/i18n";
import { ApiError } from "@/api/client";
import { almostFull, destinationErrorKey, formBody, emptyForm, missingFields } from "@/lib/destinations";
import { errorKey } from "@/lib/errors";
import { formatBytes } from "@/lib/format";
import { routes } from "@/router";
import { useAuthStore } from "@/stores/auth";
import { createMemoryHistory, createRouter } from "vue-router";
import DestinationsView from "@/views/DestinationsView.vue";
import { ADMIN, InlineTeleport, mockApi, mountApp, OBSERVER, STEP_UP_REFUSED } from "./helpers";

afterEach(() => vi.unstubAllGlobals());

// Invented values only.
const PASSWORD = "test-only-sftp-pass-1";
const HOST_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAABAgMEBQYHCAkKCwwNDg8QERITFBUWFxgZGhscHR4f";
const NAS: Destination = {
  id: "0190a0b2-0000-7000-8000-0000000000d1",
  name: "nas-example",
  kind: "local",
  role: "primary",
  root: "ferryway",
  enabled: true,
  status: "ok",
  status_since: "2026-12-10T10:00:00Z",
  last_error: null,
  process: "running",
  params: { path: "/srv/ferryway-backup" },
  secrets_set: {},
  warnings: [],
  host_key_fingerprint: null,
  last_test_at: "2026-12-10T10:00:00Z",
  last_test_result: null,
  space_total: 2_000_000_000_000,
  space_used: 500_000_000_000,
  space_free: 1_500_000_000_000,
  space_at: "2026-12-10T10:00:00Z",
  repository_count: 2,
  stack_count: 2,
  created_at: "2026-12-10T10:00:00Z",
  updated_at: "2026-12-10T10:00:00Z",
};
const FTP: Destination = {
  ...NAS,
  id: "0190a0b2-0000-7000-8000-0000000000d2",
  name: "ftp-plain",
  kind: "ftp",
  status: "failing",
  last_error: "ERROR : couldn't connect: login refused for user backup",
  process: "starting",
  params: { host: "ftp.example.test", port: 21, user: "backup", tls: "none" },
  secrets_set: { password: true },
  warnings: ["plain_ftp"],
  space_total: null,
  space_used: null,
  space_free: null,
  repository_count: 0,
};
const PASSED: TestResult = {
  ok: true,
  steps: [
    { name: "host_key", ok: true, duration_ms: 900, message: "host key received", warning: false },
    { name: "connect", ok: true, duration_ms: 1200, message: null, warning: false },
    { name: "write_read_delete", ok: true, duration_ms: 2100, message: null, warning: false },
    { name: "free_space", ok: true, duration_ms: 300, message: null, warning: false },
    { name: "existing_data", ok: true, duration_ms: 0, message: null, warning: false },
  ],
  space: { total: 100, used: 10, free: 90 },
  host_key: HOST_KEY,
  host_key_fingerprint: "SHA256:fakeFingerprintOnlyForTests",
  existing_data: false,
};

async function mountAs(user: typeof ADMIN | typeof OBSERVER, locale: "en" | "it" = "en") {
  const ctx = await mountApp(DestinationsView, { path: "/destinations", locale });
  useAuthStore().setUser(user);
  await flushPromises();
  return ctx;
}

async function submit(w: VueWrapper, testid: string) {
  w.get(`[data-testid="${testid}"]`).element.closest("form")!.dispatchEvent(new Event("submit"));
  await flushPromises();
}

describe("destinations page", () => {
  it("lists destinations with status as text, space and warnings; observers get no forms", async () => {
    mockApi({ "GET /destinations": { body: [NAS, FTP] } });
    const { wrapper: w } = await mountAs(OBSERVER, "it");
    const nas = w.get('[data-testid="destination-nas-example"]');
    expect(nas.get('[data-testid="destination-status"]').text()).toBe("Funziona");
    expect(nas.get('[data-testid="destination-space"]').text()).toContain("liberi su");
    expect(nas.get('[data-testid="destination-used"]').text()).toContain("occupati");
    expect(nas.get('[data-testid="destination-repos"]').text()).toBe("2");
    const ftp = w.get('[data-testid="destination-ftp-plain"]');
    expect(ftp.get('[data-testid="destination-status"]').text()).toBe("Non funziona");
    expect(ftp.get('[data-testid="destination-warning"]').text()).toContain("in chiaro");
    expect(ftp.get('[data-testid="destination-space"]').text()).toBe("Questa destinazione non lo comunica");
    expect(w.find('[data-testid="destination-add"]').exists()).toBe(false);
    expect(w.find('[data-testid="destination-edit-nas-example"]').exists()).toBe(false);
    expect(w.find('[data-testid="destination-repos-nas-example"]').exists()).toBe(true);
    w.unmount();
  });

  it("shows the repositories of a destination", async () => {
    mockApi({
      "GET /destinations": { body: [NAS] },
      "GET /repositories": {
        body: [
          {
            id: "0190a0b2-0000-7000-8000-0000000000f1",
            stack_id: "0190a0b2-0000-7000-8000-0000000000c1",
            stack_name: "app-example",
            node_name: "node-example",
            destination_id: NAS.id,
            destination_name: NAS.name,
            path: "repos/0190a0b2-0000-7000-8000-0000000000f1",
            status: "ready",
            restic_id: null,
            repo_version: 2,
            last_check_at: null,
            last_check_result: null,
            created_at: "2026-12-10T10:00:00Z",
          },
        ],
      },
    });
    const { wrapper: w } = await mountAs(ADMIN);
    await w.get('[data-testid="destination-repos-nas-example"]').trigger("click");
    await flushPromises();
    const row = w.get('[data-testid="repository-app-example"]');
    expect(row.text()).toContain("node-example");
    expect(row.text()).toContain("Ready");
    w.unmount();
  });

  it("adds an SFTP destination: test, confirm the host key, save without a code, and forgets the password", async () => {
    const created = { ...NAS, id: "0190a0b2-0000-7000-8000-0000000000d3", name: "sftp-example", kind: "sftp" as const };
    const api = mockApi({
      "GET /destinations": [{ body: [] }, { body: [created] }],
      "POST /destinations/test": { body: PASSED },
      "POST /destinations": [STEP_UP_REFUSED, { status: 201, body: created }],
    });
    const { wrapper: w } = await mountAs(ADMIN);
    expect(w.find('[data-testid="destinations-empty"]').exists()).toBe(true);
    await w.get('[data-testid="destination-add"]').trigger("click");
    await w.get('[data-testid="dest-kind"]').setValue("sftp");
    await w.get('[data-testid="dest-test"]').trigger("click");
    await flushPromises();
    expect(w.text()).toContain("This field is required.");
    expect(api.find("POST", "/destinations/test")).toHaveLength(0);

    await w.get('[data-testid="dest-name"]').setValue("sftp-example");
    await w.get('[data-testid="dest-host"]').setValue("192.0.2.30");
    await w.get('[data-testid="dest-user"]').setValue("backup");
    await w.get('[data-testid="dest-password"]').setValue(PASSWORD);
    // Saving before the test is refused in the form.
    await submit(w, "dest-submit");
    expect(w.get('[data-testid="dest-form-error"]').text()).toContain("Run the test first");

    await w.get('[data-testid="dest-test"]').trigger("click");
    await flushPromises();
    const testCall = api.find("POST", "/destinations/test")[0]!;
    expect(testCall.body).toEqual({
      kind: "sftp",
      root: "ferryway",
      params: { host: "192.0.2.30", user: "backup" },
      secrets: { password: PASSWORD },
    });
    expect(w.get('[data-testid="destination-test-result"]').text()).toContain("All steps passed.");
    expect(w.get('[data-testid="dest-fingerprint"]').text()).toBe("SHA256:fakeFingerprintOnlyForTests");
    // Not trusted yet: still refused.
    await submit(w, "dest-submit");
    expect(w.get('[data-testid="dest-form-error"]').text()).toContain("Run the test first");
    await w.get('[data-testid="dest-trust-key"]').setValue(true);
    await submit(w, "dest-submit");
    // Saved at once; the first request is refused, then tried again.
    expect(w.find('[data-testid="totp-input"]').exists()).toBe(false);
    expect(w.get('[data-testid="stepup-submit"]').text()).toBe("Try again");
    await submit(w, "stepup-submit");
    const saves = api.find("POST", "/destinations");
    expect(saves).toHaveLength(2);
    expect(saves[1]!.headers["x-ferryway-totp"]).toBeUndefined();
    expect(saves[1]!.body).toEqual({
      name: "sftp-example",
      kind: "sftp",
      root: "ferryway",
      params: { host: "192.0.2.30", user: "backup", host_keys: HOST_KEY },
      secrets: { password: PASSWORD },
    });
    expect(w.get('[data-testid="destination-success"]').text()).toContain("sftp-example added");
    // The password is gone from the page and the form.
    expect(w.html()).not.toContain(PASSWORD);
    await w.get('[data-testid="destination-add"]').trigger("click");
    await w.get('[data-testid="dest-kind"]').setValue("sftp");
    expect((w.get('[data-testid="dest-password"]').element as HTMLInputElement).value).toBe("");
    w.unmount();
  });

  it("adds an NFS share with the server and the shared folder only, and helps when it is refused", async () => {
    const failed = { ok: false, tested_at: "2026-12-30T10:00:00Z", steps: [{ name: "connect", ok: false, message: "nfs mount: permission denied", duration_ms: 20 }], space: null, host_key: null, host_key_fingerprint: null };
    const api = mockApi({ "GET /destinations": { body: [] }, "POST /destinations/test": { body: failed } });
    const { wrapper: w } = await mountAs(ADMIN);
    await w.get('[data-testid="destination-add"]').trigger("click");
    await w.get('[data-testid="dest-kind"]').setValue("nfs");
    expect(w.find('[data-testid="dest-password"]').exists()).toBe(false);
    await w.get('[data-testid="dest-name"]').setValue("nas-example");
    await w.get('[data-testid="dest-host"]').setValue("192.0.2.30");
    await w.get('[data-testid="dest-export"]').setValue("/volume1/backup");
    expect(w.find('[data-testid="dest-nfs-help"]').exists()).toBe(false);
    await w.get('[data-testid="dest-test"]').trigger("click");
    await flushPromises();
    expect(api.find("POST", "/destinations/test")[0]!.body).toMatchObject({ kind: "nfs", params: { host: "192.0.2.30", export: "/volume1/backup" } });
    expect(w.get('[data-testid="dest-nfs-help"]').text()).toContain("map all users");
    w.unmount();
  });

  it("starts FTP on explicit FTPS and warns about plain FTP", async () => {
    mockApi({ "GET /destinations": { body: [] } });
    const { wrapper: w } = await mountAs(ADMIN);
    await w.get('[data-testid="destination-add"]').trigger("click");
    await w.get('[data-testid="dest-kind"]').setValue("ftp");
    expect((w.get('[data-testid="dest-tls-explicit"]').element as HTMLInputElement).checked).toBe(true);
    expect(w.find('[data-testid="plain-ftp-warning"]').exists()).toBe(false);
    await w.get('[data-testid="dest-tls-none"]').setValue(true);
    expect(w.get('[data-testid="plain-ftp-warning"]').text()).toContain("in clear");
    w.unmount();
  });

  it("warns about an http:// S3 endpoint", async () => {
    mockApi({ "GET /destinations": { body: [] } });
    const { wrapper: w } = await mountAs(ADMIN);
    await w.get('[data-testid="destination-add"]').trigger("click");
    await w.get('[data-testid="dest-kind"]').setValue("s3");
    await w.get('[data-testid="dest-endpoint"]').setValue("https://s3.example.test");
    expect(w.find('[data-testid="plain-s3-warning"]').exists()).toBe(false);
    await w.get('[data-testid="dest-endpoint"]').setValue("http://198.51.100.7:3900");
    expect(w.get('[data-testid="plain-s3-warning"]').text()).toContain("in clear");
    w.unmount();
  });

  it("deletes a destination after the typed name and a step-up code, and explains refusals", async () => {
    const api = mockApi({
      "GET /destinations": { body: [NAS] },
      "DELETE /destinations/0190a0b2-0000-7000-8000-0000000000d1": {
        status: 409,
        body: { detail: "x", code: "destination_has_repositories" },
      },
    });
    const { wrapper: w } = await mountAs(ADMIN);
    await w.get('[data-testid="destination-delete-nas-example"]').trigger("click");
    await w.get('[data-testid="typed-name"]').setValue("nas-example");
    await submit(w, "typed-submit");
    await w.get('[data-testid="totp-input"]').setValue("123456");
    await submit(w, "stepup-submit");
    const call = api.find("DELETE", `/destinations/${NAS.id}`)[0]!;
    expect(call.body).toEqual({ name: "nas-example" });
    expect(w.get('[data-testid="destination-error"]').text()).toContain("holds repositories");
    w.unmount();
  });

  it("removes a disabled destination from the catalog; a failing one must be disabled first", async () => {
    const FAILING: Destination = { ...FTP, id: "0190a0b2-0000-7000-8000-0000000000d5", name: "ftp-failing", enabled: true, status: "failing" };
    const LOST: Destination = { ...FTP, repository_count: 3, enabled: false, status: "disabled" };
    const OFF: Destination = { ...NAS, id: "0190a0b2-0000-7000-8000-0000000000d4", name: "nas-off", enabled: false, status: "disabled" };
    const api = mockApi({
      "GET /destinations": [{ body: [NAS, FAILING, LOST, OFF] }, { body: [NAS, FAILING, OFF] }],
      [`POST /destinations/${LOST.id}/forget`]: {
        body: { id: LOST.id, name: LOST.name, repositories: 3, copies: 12, unknown_snapshots: 1 },
      },
      [`POST /destinations/${OFF.id}/forget`]: { status: 409, body: { detail: "x", code: "destination_in_use" } },
    });
    const { wrapper: w } = await mountAs(ADMIN);
    // Only while it is disabled; a failing one says to disable it first.
    expect(w.find('[data-testid="destination-forget-nas-example"]').exists()).toBe(false);
    expect(w.find('[data-testid="destination-forget-hint-nas-example"]').exists()).toBe(false);
    expect(w.find('[data-testid="destination-forget-ftp-failing"]').exists()).toBe(false);
    expect(w.get('[data-testid="destination-forget-hint-ftp-failing"]').text()).toContain("disable it first");
    expect(w.find('[data-testid="destination-toggle-ftp-failing"]').text()).toBe("Disable");
    expect(w.find('[data-testid="destination-forget-hint-nas-off"]').exists()).toBe(false);
    expect(w.find('[data-testid="destination-forget-nas-off"]').exists()).toBe(true);
    await w.get('[data-testid="destination-forget-ftp-plain"]').trigger("click");
    expect(w.text()).toContain("pinned ones too");
    expect(w.text()).toContain("stack repositories there (3)");
    expect(w.text()).toContain("The files on it are not touched");
    await w.get('[data-testid="typed-name"]').setValue("ftp-plain");
    await submit(w, "typed-submit");
    await w.get('[data-testid="totp-input"]').setValue("123456");
    await submit(w, "stepup-submit");
    const call = api.find("POST", `/destinations/${LOST.id}/forget`)[0]!;
    expect(call.body).toEqual({ name: "ftp-plain" });
    expect(call.headers["x-ferryway-totp"]).toBe("123456");
    expect(w.get('[data-testid="destination-success"]').text()).toBe(
      "Destination ftp-plain removed from the catalog: 12 copies forgotten.",
    );
    expect(w.find('[data-testid="destination-ftp-plain"]').exists()).toBe(false);
    // A refusal is explained.
    await w.get('[data-testid="destination-forget-nas-off"]').trigger("click");
    await w.get('[data-testid="typed-name"]').setValue("nas-off");
    await submit(w, "typed-submit");
    await w.get('[data-testid="totp-input"]').setValue("654321");
    await submit(w, "stepup-submit");
    expect(w.get('[data-testid="destination-error"]').text()).toContain("Wait for them to finish");
    w.unmount();
  });

  it("offers no removal from the catalog to observers", async () => {
    const OFF: Destination = { ...NAS, enabled: false, status: "disabled" };
    const FAILING: Destination = { ...FTP, enabled: true, status: "failing" };
    mockApi({ "GET /destinations": { body: [OFF, FAILING] } });
    const { wrapper: w } = await mountAs(OBSERVER);
    expect(w.find('[data-testid="destination-forget-nas-example"]').exists()).toBe(false);
    expect(w.find('[data-testid="destination-forget-ftp-plain"]').exists()).toBe(false);
    expect(w.find('[data-testid="destination-forget-hint-ftp-plain"]').exists()).toBe(false);
    w.unmount();
  });
});

describe("stack destination", () => {
  it("chooses the destination of a stack and creates its repository", async () => {
    const stackId = "0190a0b2-0000-7000-8000-0000000000c1";
    const api = mockApi({
      "GET /destinations": { body: [NAS] },
      [`GET /stacks/${stackId}/destination`]: [
        { body: { stack_id: stackId, destination_id: null, destination_name: null } },
        { body: { stack_id: stackId, destination_id: NAS.id, destination_name: NAS.name } },
      ],
      "GET /repositories": { body: [] },
      [`PUT /stacks/${stackId}/destination`]: {
        body: { stack_id: stackId, destination_id: NAS.id, destination_name: NAS.name },
      },
      "POST /repositories": {
        body: {
          created: true,
          message: null,
          repository: { id: "r", stack_id: stackId, destination_id: NAS.id, status: "ready", path: "repos/r" },
        },
      },
    });
    setActivePinia(createPinia());
    const w = mount(StackDestination, {
      props: { stackId, admin: true },
      global: { plugins: [createAppI18n("en")] },
    });
    await flushPromises();
    expect(w.get('[data-testid="stack-destination-none"]').text()).toContain("cannot be backed up");
    await w.get('[data-testid="stack-destination-select"]').setValue(NAS.id);
    await w.get('[data-testid="stack-destination-save"]').trigger("click");
    await flushPromises();
    expect(api.find("PUT", `/stacks/${stackId}/destination`)[0]!.body).toEqual({ destination_id: NAS.id });
    expect(w.get('[data-testid="stack-destination-current"]').text()).toBe("nas-example");
    await w.get('[data-testid="stack-repository-create"]').trigger("click");
    await flushPromises();
    expect(w.get('[data-testid="stack-repository"]').text()).toContain("Ready");
    w.unmount();
  });
});

describe("stack destination change with copies", () => {
  const stackId = "0190a0b2-0000-7000-8000-0000000000c2";
  const OTHER: Destination = { ...NAS, id: "0190a0b2-0000-7000-8000-0000000000d3", name: "nas-new" };
  const linked = {
    stack_id: stackId,
    destination_id: NAS.id,
    destination_name: NAS.name,
    copies: 3,
    change_operation_id: null,
    kept_elsewhere: [],
  };

  async function mountChange(table: Record<string, unknown>, choose = true) {
    const api = mockApi({
      "GET /destinations": { body: [NAS, OTHER] },
      "GET /repositories": { body: [] },
      ...(table as Record<string, never>),
    });
    setActivePinia(createPinia());
    const router = createRouter({ history: createMemoryHistory(), routes });
    await router.push("/");
    const w = mount(StackDestination, {
      props: { stackId, admin: true, stackName: "example" },
      attachTo: document.body,
      global: { plugins: [createAppI18n("en"), router], stubs: { teleport: InlineTeleport } },
    });
    await flushPromises();
    if (choose) await w.get('[data-testid="stack-destination-select"]').setValue(OTHER.id);
    return { api, w, router };
  }

  it("notices the end of a running change and keeps an unsaved pick", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval"] });
    try {
      const { w } = await mountChange(
        { [`GET /stacks/${stackId}/destination`]: [{ body: { ...linked, change_operation_id: "op-1" } }, { body: linked }] },
        false,
      );
      expect(w.find('[data-testid="stack-destination-change-running"]').exists()).toBe(true);
      await vi.advanceTimersByTimeAsync(16_000);
      expect(w.find('[data-testid="stack-destination-change-running"]').exists()).toBe(false);
      await w.get('[data-testid="stack-destination-select"]').setValue(OTHER.id);
      await vi.advanceTimersByTimeAsync(16_000);
      expect((w.get('[data-testid="stack-destination-select"]').element as HTMLSelectElement).value).toBe(OTHER.id);
      w.unmount();
    } finally {
      vi.useRealTimers();
    }
  });

  it("keeps the copies on the old destination", async () => {
    const { api, w } = await mountChange({
      [`GET /stacks/${stackId}/destination`]: [
        { body: linked },
        {
          body: {
            ...linked,
            destination_id: OTHER.id,
            destination_name: OTHER.name,
            copies: 0,
            kept_elsewhere: [{ destination_id: NAS.id, destination_name: NAS.name, copies: 3 }],
          },
        },
      ],
      [`PUT /stacks/${stackId}/destination`]: { body: {} },
    });
    // A plain save is not offered: the copies need a choice.
    expect(w.find('[data-testid="stack-destination-save"]').exists()).toBe(false);
    expect(w.get('[data-testid="stack-destination-choice"]').text()).toContain("What happens to the 3 copies on nas-example?");
    // Nothing is chosen beforehand: the apply button waits for the administrator's choice.
    expect((w.get('[data-testid="choice-move"]').element as HTMLInputElement).checked).toBe(false);
    expect((w.get('[data-testid="choice-keep"]').element as HTMLInputElement).checked).toBe(false);
    expect(w.get('[data-testid="stack-destination-apply"]').attributes("disabled")).toBeDefined();
    expect(w.find('[data-testid="choice-name"]').exists()).toBe(false);
    await w.get('[data-testid="choice-keep"]').setValue(true);
    expect(w.get('[data-testid="stack-destination-apply"]').attributes("disabled")).toBeUndefined();
    await w.get('[data-testid="stack-destination-apply"]').trigger("click");
    await flushPromises();
    expect(api.find("PUT", `/stacks/${stackId}/destination`)[0]!.body).toEqual({ destination_id: OTHER.id, keep_copies: true });
    expect(w.text()).toContain("The copies stay on nas-example.");
    expect(w.get('[data-testid="stack-destination-kept"]').text()).toContain("Copies kept on nas-example: 3");
    w.unmount();
  });

  it("moves the stack and its copies after the typed name and a step-up code", async () => {
    const opId = "0190a0b2-0000-7000-8000-0000000000e1";
    const { api, w, router } = await mountChange({
      [`GET /stacks/${stackId}/destination`]: { body: linked },
      [`POST /stacks/${stackId}/destination/move`]: [
        { status: 409, body: { detail: "busy", code: "repository_busy" } },
        { status: 202, body: { operation_id: opId } },
      ],
    });
    await w.get('[data-testid="choice-move"]').setValue(true);
    await w.get('[data-testid="choice-name"]').setValue("exemple");
    await w.get('[data-testid="stack-destination-apply"]').trigger("click");
    await flushPromises();
    expect(w.text()).toContain("The name does not match example.");
    expect(api.find("POST", `/stacks/${stackId}/destination/move`)).toHaveLength(0);
    await w.get('[data-testid="choice-name"]').setValue("example");
    await w.get('[data-testid="stack-destination-apply"]').trigger("click");
    await flushPromises();
    await w.get('[data-testid="totp-input"]').setValue("123456");
    await submit(w, "stepup-submit");
    expect(w.text()).toContain("The repository is busy");
    await w.get('[data-testid="stack-destination-apply"]').trigger("click");
    await flushPromises();
    await w.get('[data-testid="totp-input"]').setValue("654321");
    await submit(w, "stepup-submit");
    const calls = api.find("POST", `/stacks/${stackId}/destination/move`);
    expect(calls[1]!.body).toEqual({ destination_id: OTHER.id, name: "example" });
    expect(calls[1]!.headers["x-ferryway-totp"]).toBe("654321");
    expect(router.currentRoute.value.name).toBe("operation");
    expect(router.currentRoute.value.params.id).toBe(opId);
    w.unmount();
  });

  it("deletes the copies left on an old destination after the typed name and a step-up code", async () => {
    const opId = "0190a0b2-0000-7000-8000-0000000000e3";
    const moved = {
      ...linked,
      destination_id: OTHER.id,
      destination_name: OTHER.name,
      copies: 0,
      kept_elsewhere: [{ destination_id: NAS.id, destination_name: NAS.name, copies: 2, missing: 1 }],
    };
    const { api, w, router } = await mountChange(
      {
        [`GET /stacks/${stackId}/destination`]: { body: moved },
        [`POST /stacks/${stackId}/old-copies/delete`]: [
          { status: 409, body: { detail: "busy", code: "repository_busy" } },
          { status: 202, body: { operation_id: opId } },
        ],
      },
      false,
    );
    const kept = w.get('[data-testid="stack-destination-kept"]').text();
    expect(kept).toContain("Copies kept on nas-example: 2");
    expect(kept).toContain("Missing copies on nas-example: 1");
    await w.get('[data-testid="old-copies-delete"]').trigger("click");
    expect(w.get('[data-testid="old-copies-confirm"]').text()).toContain("the most recent too");
    await w.get('[data-testid="old-copies-name"]').setValue("exemple");
    await w.get('[data-testid="old-copies-apply"]').trigger("click");
    await flushPromises();
    expect(w.text()).toContain("The name does not match example.");
    expect(api.find("POST", `/stacks/${stackId}/old-copies/delete`)).toHaveLength(0);
    await w.get('[data-testid="old-copies-name"]').setValue("example");
    await w.get('[data-testid="old-copies-apply"]').trigger("click");
    await flushPromises();
    await w.get('[data-testid="totp-input"]').setValue("123456");
    await submit(w, "stepup-submit");
    // Refused while the repository is in use: the text of this action, the form stays.
    expect(w.text()).toContain("is in use (a restore, maintenance or another removal)");
    await w.get('[data-testid="old-copies-apply"]').trigger("click");
    await flushPromises();
    await w.get('[data-testid="totp-input"]').setValue("654321");
    await submit(w, "stepup-submit");
    const calls = api.find("POST", `/stacks/${stackId}/old-copies/delete`);
    expect(calls[1]!.body).toEqual({ destination_id: NAS.id, name: "example" });
    expect(calls[1]!.headers["x-ferryway-totp"]).toBe("654321");
    expect(router.currentRoute.value.name).toBe("operation");
    expect(router.currentRoute.value.params.id).toBe(opId);
    w.unmount();
  });

  it("points to the removal from the catalog when the old destination is disabled or failing", async () => {
    const moved = {
      ...linked,
      destination_id: OTHER.id,
      destination_name: OTHER.name,
      copies: 0,
      kept_elsewhere: [{ destination_id: NAS.id, destination_name: NAS.name, copies: 2, missing: 0 }],
    };
    const { w } = await mountChange(
      {
        [`GET /stacks/${stackId}/destination`]: { body: moved },
        [`POST /stacks/${stackId}/old-copies/delete`]: [
          { status: 409, body: { detail: "x", code: "destination_disabled" } },
          { status: 409, body: { detail: "x", code: "destination_failing" } },
        ],
      },
      false,
    );
    for (const [code, text] of [
      ["111111", "Enable it to delete these copies, or remove it from the catalog"],
      ["222222", "disable it first, then remove it from the catalog"],
    ] as const) {
      if (!w.find('[data-testid="old-copies-confirm"]').exists()) {
        await w.get('[data-testid="old-copies-delete"]').trigger("click");
      }
      await w.get('[data-testid="old-copies-name"]').setValue("example");
      await w.get('[data-testid="old-copies-apply"]').trigger("click");
      await flushPromises();
      await w.get('[data-testid="totp-input"]').setValue(code);
      await submit(w, "stepup-submit");
      expect(w.text()).toContain(text);
      expect(w.text()).toContain("remove it from the catalog on the Destinations page");
    }
    w.unmount();
  });

  it("offers no deletion of old copies to an observer", async () => {
    const api = mockApi({
      "GET /destinations": { body: [NAS, OTHER] },
      "GET /repositories": { body: [] },
      [`GET /stacks/${stackId}/destination`]: {
        body: {
          ...linked,
          destination_id: OTHER.id,
          destination_name: OTHER.name,
          copies: 0,
          kept_elsewhere: [{ destination_id: NAS.id, destination_name: NAS.name, copies: 2 }],
        },
      },
    });
    setActivePinia(createPinia());
    const router = createRouter({ history: createMemoryHistory(), routes });
    await router.push("/");
    const w = mount(StackDestination, {
      props: { stackId, admin: false, stackName: "example" },
      global: { plugins: [createAppI18n("en"), router], stubs: { teleport: InlineTeleport } },
    });
    await flushPromises();
    expect(w.get('[data-testid="stack-destination-kept"]').text()).toContain("Copies kept on nas-example: 2");
    expect(w.find('[data-testid="old-copies-delete"]').exists()).toBe(false);
    expect(api.calls.length).toBeGreaterThan(0);
    w.unmount();
  });

  it("shows a change in progress instead of the form", async () => {
    const { w } = await mountChange(
      { [`GET /stacks/${stackId}/destination`]: { body: { ...linked, change_operation_id: "0190a0b2-0000-7000-8000-0000000000e2" } } },
      false,
    );
    expect(w.get('[data-testid="stack-destination-change-running"]').text()).toContain("in progress");
    expect(w.find('[data-testid="stack-destination-select"]').exists()).toBe(false);
    w.unmount();
  });

  const THIRD: Destination = { ...NAS, id: "0190a0b2-0000-7000-8000-0000000000d4", name: "nas-third" };
  const unchosen = (w: VueWrapper) => {
    expect((w.get('[data-testid="choice-move"]').element as HTMLInputElement).checked).toBe(false);
    expect((w.get('[data-testid="choice-keep"]').element as HTMLInputElement).checked).toBe(false);
    expect(w.get('[data-testid="stack-destination-apply"]').attributes("disabled")).toBeDefined();
  };

  it("asks again when another destination is picked: no earlier move choice or typed name is kept", async () => {
    const { w } = await mountChange({
      "GET /destinations": { body: [NAS, OTHER, THIRD] },
      [`GET /stacks/${stackId}/destination`]: { body: linked },
    });
    await w.get('[data-testid="choice-move"]').setValue(true);
    await w.get('[data-testid="choice-name"]').setValue("exemple");
    await w.get('[data-testid="stack-destination-apply"]').trigger("click");
    await flushPromises();
    expect(w.text()).toContain("The name does not match example.");
    await w.get('[data-testid="stack-destination-select"]').setValue(THIRD.id);
    unchosen(w);
    expect(w.find('[data-testid="choice-name"]').exists()).toBe(false);
    await w.get('[data-testid="choice-move"]').setValue(true);
    expect((w.get('[data-testid="choice-name"]').element as HTMLInputElement).value).toBe("");
    expect(w.text()).not.toContain("The name does not match");
    w.unmount();
  });

  it("asks again after a keep: the next change starts with nothing chosen", async () => {
    // After the keep, the stack has new copies on OTHER: the next change needs the choice again.
    const onOther = { ...linked, destination_id: OTHER.id, destination_name: OTHER.name, copies: 2 };
    const { api, w } = await mountChange({
      "GET /destinations": { body: [NAS, OTHER, THIRD] },
      [`GET /stacks/${stackId}/destination`]: [{ body: linked }, { body: onOther }],
      [`PUT /stacks/${stackId}/destination`]: { body: {} },
    });
    await w.get('[data-testid="choice-keep"]').setValue(true);
    await w.get('[data-testid="stack-destination-apply"]').trigger("click");
    await flushPromises();
    expect(api.find("PUT", `/stacks/${stackId}/destination`)).toHaveLength(1);
    await w.get('[data-testid="stack-destination-select"]').setValue(THIRD.id);
    expect(w.find('[data-testid="stack-destination-choice"]').exists()).toBe(true);
    unchosen(w);
    w.unmount();
  });

  it("reads the copies again when a plain save is refused because copies appeared", async () => {
    const empty = { ...linked, copies: 0 };
    const { api, w } = await mountChange({
      [`GET /stacks/${stackId}/destination`]: [{ body: empty }, { body: linked }],
      [`PUT /stacks/${stackId}/destination`]: { status: 409, body: { detail: "copies", code: "stack_has_copies" } },
    });
    expect(w.find('[data-testid="stack-destination-choice"]').exists()).toBe(false);
    await w.get('[data-testid="stack-destination-save"]').trigger("click");
    await flushPromises();
    expect(api.find("PUT", `/stacks/${stackId}/destination`)[0]!.body).toEqual({ destination_id: OTHER.id });
    expect(w.text()).toContain("Choose whether to move them or keep them there.");
    // The pick stays and the choice now shows, with nothing chosen.
    expect((w.get('[data-testid="stack-destination-select"]').element as HTMLSelectElement).value).toBe(OTHER.id);
    expect(w.get('[data-testid="stack-destination-choice"]').text()).toContain("nas-example");
    unchosen(w);
    w.unmount();
  });

  it("names the stack when the server refuses the typed name of a move", async () => {
    const { w } = await mountChange({
      [`GET /stacks/${stackId}/destination`]: { body: linked },
      [`POST /stacks/${stackId}/destination/move`]: { status: 422, body: { detail: "name", code: "name_mismatch" } },
    });
    await w.get('[data-testid="choice-move"]').setValue(true);
    await w.get('[data-testid="choice-name"]').setValue("example");
    await w.get('[data-testid="stack-destination-apply"]').trigger("click");
    await flushPromises();
    await w.get('[data-testid="totp-input"]').setValue("123456");
    await submit(w, "stepup-submit");
    expect(w.text()).toContain("The name does not match example.");
    expect(w.text()).not.toContain("Type the destination name exactly");
    w.unmount();
  });
});

describe("destination form after a save", () => {
  const SFTP: Destination = {
    ...NAS,
    name: "sftp-example",
    kind: "sftp",
    params: { host: "192.0.2.30", user: "backup", host_keys: "ssh-ed25519 OLDKEY" },
    secrets_set: { password: true },
    host_key_fingerprint: "SHA256:oldFingerprintOnlyForTests",
  };

  it("keeps what was typed and says why the save was refused", async () => {
    mockApi({
      "GET /destinations": { body: [NAS] },
      [`PATCH /destinations/${NAS.id}`]: { status: 409, body: { code: "name_taken" } },
    });
    const { wrapper: w } = await mountAs(ADMIN);
    await w.get(`[data-testid="destination-edit-${NAS.name}"]`).trigger("click");
    await w.get('[data-testid="dest-name"]').setValue("other-example");
    await submit(w, "dest-submit");
    expect((w.get('[data-testid="dest-name"]').element as HTMLInputElement).value).toBe("other-example");
    expect(w.find('[data-testid="dest-form-error"]').exists()).toBe(true);
    w.unmount();
  });

  it("accepts a new host key of a server that was installed again", async () => {
    const api = mockApi({
      "GET /destinations": { body: [SFTP] },
      "POST /destinations/test": { body: PASSED },
      [`PATCH /destinations/${SFTP.id}`]: { body: SFTP },
    });
    const { wrapper: w } = await mountAs(ADMIN);
    await w.get(`[data-testid="destination-edit-${SFTP.name}"]`).trigger("click");
    await w.get('[data-testid="dest-host-key-reset"]').trigger("click");
    await flushPromises();
    // Stored secrets go only to the server they were entered for: the password is asked again.
    expect(api.find("POST", "/destinations/test")).toHaveLength(0);
    expect(w.text()).toContain("This field is required.");
    await w.get('[data-testid="dest-password"]').setValue(PASSWORD);
    await w.get('[data-testid="dest-test"]').trigger("click");
    await flushPromises();
    expect((api.find("POST", "/destinations/test")[0]!.body as { params: object }).params).not.toHaveProperty("host_keys");
    await submit(w, "dest-submit");
    expect(w.get('[data-testid="dest-form-error"]').text()).toContain("Run the test first");
    await w.get('[data-testid="dest-trust-key"]').setValue(true);
    await submit(w, "dest-submit");
    expect(api.find("PATCH", `/destinations/${SFTP.id}`)[0]!.body).toMatchObject({
      params: { host_keys: HOST_KEY },
      secrets: { password: PASSWORD },
    });
    w.unmount();
  });
});

describe("destinations that cannot be loaded", () => {
  it("offers to try again", async () => {
    mockApi({ "GET /destinations": [{ status: 500, body: {} }, { body: [NAS] }] });
    const { wrapper: w } = await mountApp(DestinationsView, { path: "/destinations" });
    await flushPromises();
    await w.get('[data-testid="destinations-retry"]').trigger("click");
    await flushPromises();
    expect(w.text()).toContain("nas-example");
    expect(w.find('[data-testid="destinations-retry"]').exists()).toBe(false);
    w.unmount();
  });
});

describe("destination helpers", () => {
  it("sends only the fields of the kind and only the typed secrets", () => {
    const f = { ...emptyForm("s3"), bucket: "bucket-a", accessKeyId: "AKexample", host: "ignored", password: "ignored" };
    expect(formBody(f)).toEqual({
      kind: "s3",
      root: "ferryway",
      params: { provider: "Other", bucket: "bucket-a", force_path_style: true },
      secrets: { access_key_id: "AKexample" },
    });
    expect(missingFields(f)).toEqual(["secretAccessKey"]);
    expect(missingFields(f, { secret_access_key: true })).toEqual([]);
  });

  it("sends the user of an NFS share only when it was given", () => {
    const f = { ...emptyForm("nfs"), host: "192.0.2.30", exportPath: "/volume1/backup" };
    expect(formBody(f).params).toEqual({ host: "192.0.2.30", export: "/volume1/backup" });
    expect(formBody({ ...f, uid: "0", gid: "100" }).params).toMatchObject({ uid: 0, gid: 100 });
    expect(missingFields(emptyForm("nfs"))).toEqual(["host", "exportPath"]);
  });

  it("formats sizes and flags an almost full destination", () => {
    expect(formatBytes(1_500_000_000_000, "en")).toBe("1.5 TB");
    expect(almostFull({ space_total: 100 * 1024 ** 3, space_free: 4 * 1024 ** 3 })).toBe(true);
    expect(almostFull({ space_total: null, space_free: null })).toBe(false);
  });

  it("maps the refusals of a destination change to messages", () => {
    expect(destinationErrorKey(new ApiError(422, "secrets_required"))).toBe("destinations.errors.secretsRequired");
    expect(destinationErrorKey(new ApiError(422, "path_reserved"))).toBe("destinations.errors.pathReserved");
    expect(destinationErrorKey(new ApiError(409, "destination_not_disabled"))).toBe("destinations.errors.notDisabled");
    expect(destinationErrorKey(new ApiError(409, "repositories_not_found"))).toBe(
      "destinations.errors.repositoriesNotFound",
    );
    expect(destinationErrorKey(new ApiError(409, "backup_in_progress"))).toBe("destinations.change.errors.backupInProgress");
    expect(destinationErrorKey(new ApiError(409, "recovery_hold"))).toBe("destinations.change.errors.recoveryHold");
    expect(destinationErrorKey(new ApiError(409, "restore_in_progress"))).toBe("destinations.change.errors.restoreInProgress");
    expect(destinationErrorKey(new ApiError(409, "destination_change_running"))).toBe("destinations.change.errors.running");
    // A restore start refused while the copies move (generic error table).
    expect(errorKey(new ApiError(409, "destination_change_running"))).toBe("errors.destinationChangeRunning");
  });
});
