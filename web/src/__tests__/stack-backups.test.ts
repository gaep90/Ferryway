import { flushPromises } from "@vue/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { BackupCopy, BackupEstimate, StackDetail } from "@/api/types";
import { useAuthStore } from "@/stores/auth";
import StackDetailView from "@/views/StackDetailView.vue";
import { ADMIN, mockApi, mountApp, OBSERVER } from "./helpers";
import { COMPOSE_DETAIL } from "./stack-fixtures";

const T0 = Date.parse("2026-12-10T10:00:00Z");
const ID = COMPOSE_DETAIL.id;
const BASE = `/stacks/${ID}`;
const OP = "0190a0b2-0000-7000-8000-0000000000e1";

const STACK: StackDetail = { ...COMPOSE_DETAIL, max_downtime_minutes: 30, health_timeout_minutes: 5 };

const FIRST: BackupEstimate = {
  first_copy: true,
  included_bytes: null,
  throughput_bytes_per_s: null,
  limit_s: 1800,
  covered_bytes: null,
  estimate_s: null,
  over_limit: null,
};

const COPY: BackupCopy = {
  id: "0190a0b2-0000-7000-8000-0000000000f1",
  operation_id: OP,
  repository_id: "0190a0b2-0000-7000-8000-0000000000b1",
  kind: "manual",
  data_snapshot_id: "a".repeat(64),
  meta_snapshot_id: null,
  snapshot_time: "2026-12-10T09:00:00Z",
  size_bytes: 3_000_000,
  data_added_bytes: 1_000_000,
  file_count: 30,
  duration_s: 12,
  complete: false,
  unreadable_count: 2,
  downtime_ms: 65_000,
  status: "meta_pending",
  created_at: "2026-12-10T09:00:05Z",
};

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval", "Date"], now: T0 });
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

function api(extra: Record<string, unknown> = {}, estimate: BackupEstimate = FIRST) {
  return mockApi({
    [`GET ${BASE}`]: { body: STACK },
    [`GET ${BASE}/copies`]: { body: [] },
    [`GET ${BASE}/downtime`]: { body: [] },
    [`GET ${BASE}/estimate`]: { body: estimate },
    [`GET ${BASE}/schedules`]: { body: [] },
    ...(extra as object),
  });
}

async function openBackups(user: typeof ADMIN | typeof OBSERVER, locale: "en" | "it" = "en") {
  const ctx = await mountApp(StackDetailView, { path: `/stacks/${ID}`, locale });
  useAuthStore().setUser(user);
  await flushPromises();
  await ctx.wrapper.get('[data-testid="tab-backups"]').trigger("click");
  await flushPromises();
  return ctx;
}

describe("stack page: backups", () => {
  it("warns before the first copy with what the downtime limit covers, then starts a backup", async () => {
    const mock = api({ [`POST ${BASE}/backup`]: { status: 202, body: { operation_id: OP, queued: false } } });
    const { wrapper: w, router } = await openBackups(ADMIN);

    const warning = w.get('[data-testid="backup-first-copy"]');
    expect(warning.text()).toContain("every file is read again after the stop");
    expect(warning.text()).toContain("The data is sent first, while the stack runs.");
    expect(w.find('[data-testid="copies-empty"]').exists()).toBe(true);

    await w.get('[data-testid="backup-now"]').trigger("click");
    await flushPromises();
    expect(mock.find("POST", `${BASE}/backup`)).toHaveLength(1);
    expect(w.get('[data-testid="backup-started"]').text()).toContain("Backup started.");
    await w.get('[data-testid="backup-started-link"]').trigger("click");
    await flushPromises();
    expect(router.currentRoute.value.fullPath).toBe(`/activity/${OP}`);
    w.unmount();
  });

  it("leaves a typed downtime limit alone while the page refreshes", async () => {
    // The stack is read again every few seconds: a new object each time, with the same values.
    api({ [`GET ${BASE}`]: () => ({ body: { ...STACK } }) });
    const { wrapper: w } = await openBackups(ADMIN);
    await w.get('[data-testid="tab-settings"]').trigger("click");
    await w.get('[data-testid="backup-downtime"]').setValue("45");
    await vi.advanceTimersByTimeAsync(21_000);
    expect((w.get('[data-testid="backup-downtime"]').element as HTMLInputElement).value).toBe("45");
    w.unmount();
  });

  it("refreshes in the background only, so an unattended page signs out", async () => {
    const mock = api({ [`GET ${BASE}`]: () => ({ body: { ...STACK } }) });
    const { wrapper: w } = await openBackups(ADMIN);
    const before = mock.calls.length;
    await vi.advanceTimersByTimeAsync(21_000);
    const later = mock.calls.slice(before);
    expect(later.length).toBeGreaterThan(3);
    expect(later.filter((c) => c.headers["x-ferryway-background"] !== "1").map((c) => c.path)).toEqual([]);
    w.unmount();
  });

  it("shows the measured speed of the node, never an assumed one", async () => {
    api();
    let { wrapper: w } = await openBackups(ADMIN);
    expect(w.get('[data-testid="backup-first-copy"]').text()).toContain("not measured yet");
    expect(w.get('[data-testid="backup-first-copy"]').text()).not.toContain("per second");
    w.unmount();
    api({}, { ...FIRST, throughput_bytes_per_s: 200_000_000, covered_bytes: 360_000_000_000 });
    ({ wrapper: w } = await openBackups(ADMIN));
    expect(w.get('[data-testid="backup-first-copy"]').text()).toContain("200 MB per second");
    expect(w.get('[data-testid="backup-first-copy"]').text()).toContain("360 GB");
    expect(w.get('[data-testid="backup-first-copy"]').text()).toContain("30 min 00 s");
    w.unmount();
  });

  it("says when the backup is queued and explains a refusal", async () => {
    api({
      [`POST ${BASE}/backup`]: [
        { status: 202, body: { operation_id: OP, queued: true } },
        { status: 409, body: { detail: "already queued", code: "backup_already_queued" } },
      ],
    });
    const { wrapper: w } = await openBackups(ADMIN);
    await w.get('[data-testid="backup-now"]').trigger("click");
    await flushPromises();
    expect(w.get('[data-testid="backup-started"]').text()).toContain("this backup is queued");
    await w.get('[data-testid="backup-now"]').trigger("click");
    await flushPromises();
    expect(w.get('[data-testid="backup-start-error"]').text()).toContain("already waiting or running");
    w.unmount();
  });

  it("lists copies (incomplete, metadata pending) and the downtime history; observers cannot start", async () => {
    const mock = api(
      {
        [`GET ${BASE}/copies`]: { body: [COPY] },
        [`GET ${BASE}/downtime`]: {
          body: [
            { operation_id: OP, state: "failed", failure_reason: "downtime_limit", at: "2026-12-10T09:01:00Z", downtime_ms: 1_815_000, limit_reached: true },
          ],
        },
      },
      { ...FIRST, first_copy: false },
    );
    const { wrapper: w } = await openBackups(OBSERVER);
    expect(w.find('[data-testid="backup-now"]').exists()).toBe(false);
    // The estimate is for administrators (it goes with "back up now").
    expect(mock.find("GET", `${BASE}/estimate`)).toHaveLength(0);
    const row = w.get(`[data-testid="copy-${COPY.id}"]`);
    expect(row.text()).toContain("Manual");
    expect(row.text()).toContain("3 MB");
    expect(row.text()).toContain("1 min 05 s");
    expect(row.get('[data-testid="copy-incomplete"]').text()).toBe("Incomplete: 2 files not read");
    expect(row.get('[data-testid="copy-meta-pending"]').text()).toBe("Metadata pending");
    expect(row.find(`[data-testid="copy-restore-${COPY.id}"]`).exists()).toBe(false); // admins only
    const history = w.get('[data-testid="downtime-table"]');
    expect(history.text()).toContain("30 min 15 s");
    expect(history.get('[data-testid="downtime-limit-reached"]').text()).toBe("Limit reached");
    w.unmount();
  });

  it("raises the downtime limit from the warning (settings tab)", async () => {
    const mock = api({
      [`PUT ${BASE}/backup-settings`]: { body: { max_downtime_minutes: 90, health_timeout_minutes: 5, full_check: true } },
    });
    const { wrapper: w } = await openBackups(ADMIN);
    await w.get('[data-testid="backup-raise-limit"]').trigger("click");
    await flushPromises();
    expect(w.get('[data-testid="tab-settings"]').attributes("aria-selected")).toBe("true");
    await w.get('[data-testid="backup-downtime"]').setValue("abc");
    w.get('[data-testid="backup-settings-save"]').element.closest("form")!.dispatchEvent(new Event("submit"));
    await flushPromises();
    expect(w.get('[data-testid="backup-settings-message"]').text()).toContain("Enter whole minutes");
    expect(mock.find("PUT", `${BASE}/backup-settings`)).toHaveLength(0);

    await w.get('[data-testid="backup-downtime"]').setValue("90");
    expect(w.get('[data-testid="backup-full-check"]').attributes("aria-checked")).toBe("false");
    await w.get('[data-testid="backup-full-check"]').trigger("click");
    w.get('[data-testid="backup-settings-save"]').element.closest("form")!.dispatchEvent(new Event("submit"));
    await flushPromises();
    expect(mock.find("PUT", `${BASE}/backup-settings`)[0]!.body).toEqual({ max_downtime_minutes: 90, health_timeout_minutes: 5, full_check: true });
    expect(w.get('[data-testid="backup-settings-message"]').text()).toBe("Backup settings saved.");
    w.unmount();
  });

  it("shows the settings read-only to observers, in Italian", async () => {
    api();
    const { wrapper: w } = await openBackups(OBSERVER, "it");
    await w.get('[data-testid="tab-settings"]').trigger("click");
    await flushPromises();
    expect(w.get('[data-testid="backup-settings-readonly"]').text()).toBe("Limite di fermo: 30 min. Attesa della salute: 5 min. Ricalcola tutto da fermo: spenta.");
    w.unmount();
  });

  it("lists the rounds holding the stack below its backups", async () => {
    api({
      [`GET ${BASE}/schedules`]: {
        body: [
          {
            id: "0190a0b2-0000-7000-8000-0000000000c1",
            name: "nightly-example",
            enabled: true,
            time: "02:30",
            weekdays: [0, 1, 2, 3, 4, 5, 6],
            time_zone: "UTC",
            position: 1,
            next_run_at: "2026-12-11T02:30:00Z",
            next_run_local: "2026-12-11T02:30:00",
          },
        ],
      },
    });
    const { wrapper: w } = await openBackups(OBSERVER);
    const section = w.get('[data-testid="stack-schedules"]');
    expect(section.text()).toContain("Schedules");
    expect(section.text()).toContain("nightly-example");
    expect(section.text()).toContain("position 2");
    w.unmount();
  });
});

describe("stack page: restore from a copy (stage 10)", () => {
  it("opens the restore wizard on the chosen copy", async () => {
    api({ [`GET ${BASE}/copies`]: { body: [COPY] } }, { ...FIRST, first_copy: false });
    const { wrapper: w } = await openBackups(ADMIN);
    const link = w.get(`[data-testid="copy-restore-${COPY.id}"]`);
    expect(link.attributes("href")).toBe(`/stacks/${ID}/restore?copy=${COPY.id}`);
    expect(link.attributes("aria-label")).toContain("Restore the copy of");
    expect(w.find('[data-testid="stack-restores"]').exists()).toBe(true);
    w.unmount();
  });
});
