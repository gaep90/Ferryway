// Backup of Portainer's configuration (docs/dev/phase2-portainer-design.md, 2.2 and 2.3): the
// block of each instance in Settings, its settings and the guided restore. The central's part is
// mocked from the document. Invented values only.
import { flushPromises, type VueWrapper } from "@vue/test-utils";
import { getActivePinia } from "pinia";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { AlertItem } from "@/api/alerts";
import { ApiError } from "@/api/client";
import type { PortainerBackupCopy, PortainerBackups } from "@/api/types";
import AlertCard from "@/components/alerts/AlertCard.vue";
import { messages } from "@/i18n";
import { KNOWN_TYPES, operationReasonKey, typeKey } from "@/lib/activity";
import { errorKey } from "@/lib/errors";
import { backupFailure, backupFileName, PORTAINER_BACKUP_FAILURES } from "@/lib/portainerBackups";
import { useAuthStore } from "@/stores/auth";
import PortainerView from "@/views/PortainerView.vue";
import { ADMIN, mockApi, mountApp, OBSERVER, type Reply, STEP_UP_REFUSED } from "./helpers";
import { INSTANCE } from "./stack-fixtures";

const T0 = Date.parse("2026-12-20T10:00:00Z");
const BASE = `/portainer-instances/${INSTANCE.id}`;
const RUN_NEW = "0190a0b2-0000-7000-8000-0000000000c2";
const RUN_OLD = "0190a0b2-0000-7000-8000-0000000000c1";
const OPERATION = "0190a0b2-0000-7000-8000-0000000000d1";
const PASSWORD = "fake-archive-password-0000";
const NAS = { destination_id: "0190a0b2-0000-7000-8000-0000000000b1", name: "nas-example" };
const CLOUD = { destination_id: "0190a0b2-0000-7000-8000-0000000000b2", name: "cloud-example" };
const COPY: PortainerBackupCopy = {
  run_id: RUN_NEW,
  created_at: "2026-12-20T03:00:00Z",
  portainer_version: "2.45.5",
  size_bytes: 19_000,
  sha256: "ab".repeat(32),
  destinations: [NAS, CLOUD],
  moved_since: [],
};
const OLD: PortainerBackupCopy = { ...COPY, run_id: RUN_OLD, created_at: "2026-12-13T03:00:00Z", destinations: [NAS], moved_since: ["wiki", "notes"] };
const STATE: PortainerBackups = {
  settings: { enabled: true, at: "15:30", weekdays: [0, 1, 2, 3, 4, 5, 6], keep: { keep_last: 0, daily: 7, weekly: 4, monthly: 6, yearly: 0 } },
  next_run_at: "2026-12-20T14:30:00Z",
  running: false,
  targets: [
    { ...NAS, last_success_at: "2026-12-20T03:00:00Z", failure_code: null },
    { ...CLOUD, last_success_at: "2026-12-19T03:00:00Z", failure_code: "destination_unreachable" },
  ],
  copies: [OLD, COPY],
};

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "Date"], now: T0 });
  vi.stubGlobal("URL", Object.assign(URL, { createObjectURL: vi.fn(() => "blob:fake"), revokeObjectURL: vi.fn() }));
});
afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

const get = (w: VueWrapper, id: string) => w.get(`[data-testid="${id}"]`);
const has = (w: VueWrapper, id: string) => w.find(`[data-testid="${id}"]`).exists();
const click = async (w: VueWrapper, id: string) => {
  await get(w, id).trigger("click");
  await flushPromises();
};
async function submit(w: VueWrapper, id: string) {
  get(w, id).element.closest("form")!.dispatchEvent(new Event("submit"));
  await flushPromises();
}
async function code(w: VueWrapper, value: string) {
  await get(w, "totp-input").setValue(value);
  await submit(w, "stepup-submit");
}

async function show(
  opts: { user?: typeof ADMIN | typeof OBSERVER; state?: Partial<PortainerBackups>; api?: Record<string, Reply | Reply[]>; locale?: "en" | "it" } = {},
) {
  const api = mockApi({
    "GET /portainer-instances": { body: [INSTANCE] },
    "GET /schedules/settings": { body: { max_parallel_nodes: 1, queue_wait_minutes: 60, installation_time_zone: "Europe/Rome" } },
    [`GET ${BASE}/backups`]: { body: { ...STATE, ...opts.state } },
    "GET /portainer-backups/removed": { body: [] },
    ...opts.api,
  });
  const ctx = await mountApp(PortainerView, { path: "/portainer", locale: opts.locale ?? "en" });
  useAuthStore().setUser(opts.user ?? ADMIN);
  await flushPromises();
  return { w: ctx.wrapper, router: ctx.router, api };
}
async function guide(w: VueWrapper, run = RUN_NEW) {
  await click(w, "backup-copies-toggle");
  await click(w, `restore-${run}`);
}

describe("the block of an instance", () => {
  it("shows the state per destination, the schedule and the next run on the installation's clock", async () => {
    const { w } = await show();
    expect(get(w, "backup-schedule").text()).toBe("15:30, every day, Europe/Rome");
    expect(get(w, "backup-next").text()).toMatch(/Dec 20, 2026, 3:30.PM \(Europe\/Rome\)/);
    expect(get(w, "backup-target-nas-example").text()).toContain("Copy made");
    const failed = get(w, "backup-target-cloud-example").text();
    expect(failed).toContain("Failed");
    expect(failed).toContain("Last good copy:");
    expect(failed).toContain("The destination could not be reached");
    w.unmount();
  });

  it("lists the copies, newest first, with the stacks moved since and the ones not checked", async () => {
    const { w } = await show({ state: { copies: [OLD, { ...COPY, status: "unchecked" }] } });
    expect(has(w, "backup-copies")).toBe(false);
    await click(w, "backup-copies-toggle");
    const rows = get(w, "backup-copies").findAll("li");
    expect(rows.map((r) => r.attributes("data-testid"))).toEqual([`copy-${RUN_NEW}`, `copy-${RUN_OLD}`]);
    expect(rows[0]!.text()).toContain("Not checked");
    expect(rows[0]!.text()).toContain("On nas-example, cloud-example");
    expect(rows[1]!.find('[data-testid="copy-unchecked"]').exists()).toBe(false);
    expect(get(w, "copy-moved").text()).toBe("Older than the move of wiki, notes: Portainer would look for them on the old node.");
    w.unmount();
  });

  it("says what is missing: schedule off, no destination, no copy, an unknown failure", async () => {
    const { w } = await show({ state: { settings: { ...STATE.settings, enabled: false }, next_run_at: null, targets: [], copies: [] } });
    expect(get(w, "backup-schedule").text()).toBe("The scheduled backup is off.");
    expect(has(w, "backup-next")).toBe(false);
    expect(has(w, "backup-no-targets")).toBe(true);
    expect(has(w, "backup-no-copies")).toBe(true);
    w.unmount();
    const other = await show({ state: { targets: [{ ...NAS, last_success_at: null, failure_code: "something_new" }] } });
    expect(get(other.w, "backup-failure").text()).toBe("Failure code: something_new");
    other.w.unmount();
  });

  it("refreshes in the background, without counting as activity", async () => {
    const { w, api } = await show();
    expect(api.find("GET", `${BASE}/backups`)[0]!.headers["x-ferryway-background"]).toBeUndefined();
    await vi.advanceTimersByTimeAsync(10_000);
    const calls = api.find("GET", `${BASE}/backups`);
    expect(calls).toHaveLength(2);
    expect(calls[1]!.headers["x-ferryway-background"]).toBe("1");
    w.unmount();
  });
});

describe("roles", () => {
  it("an observer sees state and copies and can start, change and restore nothing", async () => {
    const { w } = await show({ user: OBSERVER });
    expect(has(w, "backup-target-nas-example")).toBe(true);
    await click(w, "backup-copies-toggle");
    expect(has(w, `copy-${RUN_NEW}`)).toBe(true);
    for (const id of ["backup-now", "backup-settings", `restore-${RUN_NEW}`, `restore-${RUN_OLD}`]) expect(has(w, id), id).toBe(false);
    w.unmount();
  });

  it("an administrator has all of them", async () => {
    const { w } = await show();
    await click(w, "backup-copies-toggle");
    for (const id of ["backup-now", "backup-settings", `restore-${RUN_NEW}`]) expect(has(w, id), id).toBe(true);
    w.unmount();
  });
});

describe("back up now", () => {
  it("starts a run without a code, links its operation and forgets it when the run ends", async () => {
    const { w, api } = await show({
      api: {
        [`GET ${BASE}/backups`]: [{ body: STATE }, { body: { ...STATE, running: true } }, { body: STATE }],
        [`POST ${BASE}/backups`]: { status: 202, body: { operation_id: OPERATION } },
      },
    });
    await click(w, "backup-now");
    expect(api.find("POST", `${BASE}/backups`)[0]!.headers["x-ferryway-totp"]).toBeUndefined();
    expect(get(w, "backup-started").get("a").attributes("href")).toBe(`/activity/${OPERATION}`);
    expect(get(w, "backup-running").text()).toBe("Backup in progress.");
    await vi.advanceTimersByTimeAsync(10_000);
    expect(has(w, "backup-running")).toBe(false);
    expect(has(w, "backup-started")).toBe(false);
    w.unmount();
  });

  it.each([
    ["recovery_hold", "confirm"],
    ["backup_running", "already running"],
    ["no_destination", "no enabled destination"],
  ])("explains %s", async (error, text) => {
    const { w } = await show({ api: { [`POST ${BASE}/backups`]: { status: 409, body: { detail: "x", code: error } } } });
    await click(w, "backup-now");
    expect(get(w, "backup-error").text()).toContain(text);
    expect(has(w, "backup-started")).toBe(false);
    w.unmount();
  });
});

describe("settings", () => {
  it("checks the values, then saves everything without a code", async () => {
    const { w, api } = await show({ api: { [`PUT ${BASE}/backup-settings`]: [STEP_UP_REFUSED, { body: STATE.settings }] } });
    await click(w, "backup-settings");
    expect((get(w, "backup-time").element as HTMLInputElement).value).toBe("15:30");
    expect(get(w, "backup-form").text()).toContain("(Europe/Rome)");
    await get(w, "backup-time").setValue("25:00");
    await get(w, "backup-keep-daily").setValue("x");
    for (const day of [0, 1, 2, 3, 4, 5, 6]) await get(w, `backup-day-${day}`).trigger("change");
    await submit(w, "backup-submit");
    expect(get(w, "backup-form").text()).toContain("Write the time as HH:MM");
    expect(get(w, "backup-form").text()).toContain("Choose at least one day.");
    expect(get(w, "backup-form").text()).toContain("Each count is a whole number");
    expect(has(w, "totp-input")).toBe(false);

    await get(w, "backup-enabled").setValue(false);
    await get(w, "backup-time").setValue("13:05");
    await get(w, "backup-keep-daily").setValue("3");
    await get(w, "backup-day-4").trigger("change");
    await get(w, "backup-day-1").trigger("change");
    await submit(w, "backup-submit");
    expect(has(w, "totp-input")).toBe(false);
    expect(has(w, "backup-saved")).toBe(false);
    await submit(w, "stepup-submit"); // refused once, tried again
    const calls = api.find("PUT", `${BASE}/backup-settings`);
    expect(calls.map((c) => c.headers["x-ferryway-totp"])).toEqual([undefined, undefined]);
    expect(calls[1]!.body).toEqual({ enabled: false, at: "13:05", weekdays: [1, 4], keep: { keep_last: 0, daily: 3, weekly: 4, monthly: 6, yearly: 0 } });
    expect(has(w, "backup-saved")).toBe(true);
    expect(has(w, "backup-form")).toBe(false);
    w.unmount();
  });

  it("gives back what was typed when the save fails, and starts afresh after a cancel", async () => {
    const { w, api } = await show({ api: { [`PUT ${BASE}/backup-settings`]: { status: 422, body: { detail: [] } } } });
    await click(w, "backup-settings");
    await get(w, "backup-time").setValue("18:45");
    await submit(w, "backup-submit");
    await get(w, "stepup-submit").element.closest("form")!.querySelector<HTMLButtonElement>('button[type="button"]')!.click();
    await flushPromises();
    expect((get(w, "backup-time").element as HTMLInputElement).value).toBe("18:45");
    await vi.advanceTimersByTimeAsync(10_000); // a refresh leaves the form alone
    expect((get(w, "backup-time").element as HTMLInputElement).value).toBe("18:45");
    await get(w, "backup-form").findAll("button").find((b) => b.text() === "Cancel")!.trigger("click");
    await click(w, "backup-settings");
    expect((get(w, "backup-time").element as HTMLInputElement).value).toBe("15:30");
    expect(api.find("PUT", `${BASE}/backup-settings`)).toHaveLength(1);
    w.unmount();
  });

  it("explains a refused value", async () => {
    const { w } = await show({ api: { [`PUT ${BASE}/backup-settings`]: { status: 422, body: { detail: [] } } } });
    await click(w, "backup-settings");
    await submit(w, "backup-submit");
    expect(w.text()).toContain((messages.en as unknown as { errors: { invalidInput: string } }).errors.invalidInput);
    w.unmount();
  });
});

describe("restore", () => {
  const DOWNLOAD = `POST ${BASE}/backups/${RUN_NEW}/download`;
  const REVEAL = `POST ${BASE}/backups/${RUN_NEW}/password`;

  it("asks one code for the file and another for the password", async () => {
    const names: string[] = [];
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (this: HTMLAnchorElement) {
      names.push(this.download);
    });
    const { w, api } = await show({ api: { [DOWNLOAD]: { body: "fake archive" }, [REVEAL]: { body: { password: PASSWORD } } } });
    await guide(w);
    expect(get(w, "restore-guide").findAll(":scope > li")).toHaveLength(6);
    expect(get(w, "restore-guide").text()).toContain("Use version 2.45.5");
    expect(get(w, "guide-sha256").text()).toBe(COPY.sha256);

    await click(w, "guide-download");
    expect(get(w, "stepup-summary").text()).toContain("Download the copy");
    await code(w, "111111");
    expect(names).toEqual([backupFileName("portainer-example", COPY)]);
    expect(get(w, "guide-downloaded").text()).toContain(names[0]);
    expect(api.calls.some((c) => c.path.endsWith("/password"))).toBe(false);

    await click(w, "guide-password");
    expect(get(w, "stepup-summary").text()).toContain("Show the password");
    expect((get(w, "totp-input").element as HTMLInputElement).value).toBe("");
    await code(w, "222222");
    expect(get(w, "guide-password-value").text()).toBe(PASSWORD);
    const sent = api.calls.filter((c) => c.path.startsWith(`${BASE}/backups/`));
    expect(sent.map((c) => [c.path.split("/").pop(), c.headers["x-ferryway-totp"], c.body])).toEqual([
      ["download", "111111", undefined],
      ["password", "222222", undefined],
    ]);

    await click(w, "guide-password");
    expect(has(w, "guide-password-value")).toBe(false);
    w.unmount();
  });

  it("keeps the password nowhere else and drops it when the window closes", async () => {
    const log = (["log", "info", "warn", "error", "debug"] as const).map((m) => vi.spyOn(console, m));
    const { w, router } = await show({ api: { [REVEAL]: { body: { password: PASSWORD } } } });
    await guide(w);
    await click(w, "guide-password");
    await code(w, "222222");
    const kept = () =>
      JSON.stringify([getActivePinia()!.state.value, { ...localStorage }, { ...sessionStorage }, router.currentRoute.value.fullPath, location.href, log.map((s) => s.mock.calls.map(String))]);
    expect(kept()).not.toContain(PASSWORD);
    await click(w, "guide-close");
    expect(document.documentElement.outerHTML).not.toContain(PASSWORD);
    await click(w, `restore-${RUN_NEW}`);
    expect(has(w, "restore-guide")).toBe(true);
    expect(document.documentElement.outerHTML).not.toContain(PASSWORD);
    expect(kept()).not.toContain(PASSWORD);
    w.unmount();
  });

  it("ignores a password that arrives after the code dialog was closed", async () => {
    let answer = (_r: Response) => {};
    const { w, api } = await show();
    await guide(w);
    await click(w, "guide-password");
    api.fetchMock.mockImplementationOnce(() => new Promise<Response>((resolve) => (answer = resolve)));
    await code(w, "222222");
    await get(w, "stepup-submit").element.closest("form")!.querySelector<HTMLButtonElement>('button[type="button"]')!.click();
    await flushPromises();
    answer(new Response(JSON.stringify({ password: PASSWORD }), { status: 200 }));
    await flushPromises();
    expect(has(w, "restore-guide")).toBe(true);
    expect(document.documentElement.outerHTML).not.toContain(PASSWORD);
    w.unmount();
  });

  it("asks to confirm the stacks moved since the copy before any request", async () => {
    const { w, api } = await show();
    await guide(w, RUN_OLD);
    expect(get(w, "guide-moved").text()).toContain("Older than the move of wiki, notes");
    for (const button of ["guide-download", "guide-password"]) {
      await click(w, button);
      expect(get(w, "guide-moved-error").text()).toBe("Tick the box above first.");
      expect(has(w, "totp-input")).toBe(false);
    }
    await get(w, "guide-moved-confirm").setValue(true);
    expect(has(w, "guide-moved-error")).toBe(false);
    await click(w, "guide-download");
    expect(has(w, "totp-input")).toBe(true);
    expect(api.calls.filter((c) => c.method === "POST")).toEqual([]);
    w.unmount();
  });

  it("has nothing to confirm for a copy no stack was moved after", async () => {
    const { w } = await show();
    await guide(w);
    expect(has(w, "guide-moved")).toBe(false);
    w.unmount();
  });

  it.each([
    ["copy_not_found", 404, "This copy no longer exists."],
    ["destination_unreachable", 502, "No destination with this copy could be reached."],
  ])("explains %s", async (error, status, text) => {
    const { w } = await show({ api: { [DOWNLOAD]: { status, body: { detail: "x", code: error } } } });
    await guide(w);
    await click(w, "guide-download");
    await code(w, "111111");
    expect(w.text()).toContain(text);
    expect(has(w, "guide-downloaded")).toBe(false);
    w.unmount();
  });
});

describe("a repository that vanished", () => {
  const targets = [{ ...NAS, last_success_at: null, failure_code: "repository_missing" }];

  it("starts again on that destination only when an administrator asks", async () => {
    const { w, api } = await show({ state: { targets }, api: { [`POST ${BASE}/backups`]: { status: 202, body: { operation_id: OPERATION } } } });
    await click(w, "backup-now");
    await click(w, "backup-recreate-nas-example");
    const sent = api.calls.filter((c) => c.method === "POST");
    expect(sent.map((c) => c.body)).toEqual([undefined, { recreate: NAS.destination_id }]);
    w.unmount();
  });

  it("is not offered to an observer nor for another failure", async () => {
    let { w } = await show({ user: OBSERVER, state: { targets } });
    expect(has(w, "backup-recreate-nas-example")).toBe(false);
    w.unmount();
    ({ w } = await show());
    expect(has(w, "backup-recreate-cloud-example")).toBe(false);
    w.unmount();
  });
});

describe("removed instances", () => {
  const GONE = "0190a0b2-0000-7000-8000-0000000000e9";
  const removed = { "GET /portainer-backups/removed": { body: [{ instance_id: GONE, instance_name: "old-example", copies: [COPY] }] } };

  it("shows nothing while there is none", async () => {
    const { w } = await show();
    expect(has(w, "removed-backups")).toBe(false);
    w.unmount();
  });

  it("lists their copies, and the restore asks the removed instance's own route", async () => {
    const { w, api } = await show({ api: { ...removed, [`POST /portainer-instances/${GONE}/backups/${RUN_NEW}/password`]: { body: { password: PASSWORD } } } });
    await click(w, "removed-toggle-old-example");
    await click(w, `restore-${RUN_NEW}`);
    expect(get(w, "guide-last").text()).toContain("Add it as a new instance");
    await click(w, "guide-password");
    await code(w, "123456");
    expect(get(w, "guide-password-value").text()).toBe(PASSWORD);
    expect(api.calls.at(-1)!.path).toBe(`/portainer-instances/${GONE}/backups/${RUN_NEW}/password`);
    w.unmount();
  });

  it("gives an observer the list without the restore", async () => {
    const { w } = await show({ user: OBSERVER, api: removed });
    await click(w, "removed-toggle-old-example");
    expect(has(w, `copy-${RUN_NEW}`)).toBe(true);
    expect(has(w, `restore-${RUN_NEW}`)).toBe(false);
    w.unmount();
  });
});

describe("codes and texts", () => {
  const lookup = (locale: "en" | "it", key: string) => key.split(".").reduce<unknown>((o, p) => (o as Record<string, unknown> | undefined)?.[p], messages[locale]);
  const text = (key: string) => typeof lookup("en", key) === "string" && typeof lookup("it", key) === "string";

  it("every failure and error code has a text of its own", () => {
    for (const c of PORTAINER_BACKUP_FAILURES) {
      expect(backupFailure(c).key).toBe(`alerts.portainerBackupReasons.${c}`);
      expect(text(backupFailure(c).key), c).toBe(true);
      expect(operationReasonKey("portainer.backup", c, text)).toBe(`alerts.portainerBackupReasons.${c}`);
    }
    for (const c of ["recovery_hold", "backup_running", "no_destination", "copy_not_found", "destination_unreachable"]) {
      const key = errorKey(new ApiError(418, c), "portainerBackup");
      expect(key, c).not.toBe("errors.unknown");
      expect(text(key), c).toBe(true);
    }
    expect(KNOWN_TYPES).toContain("portainer.backup");
    expect(text(typeKey("portainer.backup")!)).toBe(true);
  });

  it("names the file after the instance and the time of the copy, as the page shows it", () => {
    vi.stubEnv("TZ", "Europe/Rome");
    expect(backupFileName("my portainer/è", COPY)).toBe("my-portainer-2026-12-20-0400.tar.gz.encrypted");
    expect(backupFileName("…", COPY)).toBe("portainer-2026-12-20-0400.tar.gz.encrypted");
    vi.unstubAllEnvs();
  });

  it("the alert says which Portainer and why, open and resolved, in both languages", async () => {
    const alert = {
      id: "0190a0b2-0000-7000-8000-0000000000f1",
      event: "portainer_backup_failed",
      severity: "high",
      kind: "lasting",
      status: "open",
      params: { portainer: "portainer-example", destination: "nas-example", reason: "archive_incomplete" },
      node_id: null,
      stack_id: null,
      operation_id: null,
      occurrences: 1,
      created_at: "2026-12-20T03:00:00Z",
      last_seen_at: "2026-12-20T03:00:00Z",
      closed_at: null,
      closed_by: null,
      unread: true,
      delivery_failed: false,
    } satisfies AlertItem;
    mockApi({});
    const { defineComponent, h } = await import("vue");
    const card = async (locale: "en" | "it", patch: Partial<AlertItem> = {}) => {
      const { wrapper } = await mountApp(defineComponent({ setup: () => () => h(AlertCard, { alert: { ...alert, ...patch }, admin: true }) }), { locale });
      const out = [get(wrapper, "alert-title").text(), get(wrapper, "alert-reason").text()];
      wrapper.unmount();
      return out;
    };
    expect(await card("en")).toEqual(["The configuration backup of Portainer portainer-example failed", "Portainer gave an incomplete file, so it was not kept. Ferryway tries again."]);
    expect((await card("it"))[0]).toBe("Il backup della configurazione di Portainer portainer-example non è riuscito");
    expect((await card("it", { status: "closed", closed_by: "system" }))[0]).toBe("La configurazione di Portainer portainer-example è di nuovo salvata");
  });

  it("no text says that the backup runs at night", () => {
    const all = JSON.stringify([lookup("en", "portainer.backup"), lookup("it", "portainer.backup"), lookup("en", "alerts.portainerBackupReasons"), lookup("it", "alerts.portainerBackupReasons")]);
    expect(all).not.toMatch(/night|nott[ei]|0[0-6]:\d\d/i);
  });
});
