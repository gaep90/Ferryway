import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { flushPromises, type VueWrapper } from "@vue/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { AlertChannel, AlertDetail, AlertItem } from "@/api/alerts";
import { messages, SUPPORTED_LOCALES } from "@/i18n";
import { deliveryErrorKey, displayParams, reasonKey, titleKey, titleParams } from "@/lib/alerts";
import { useAlertsStore } from "@/stores/alerts";
import { useAuthStore } from "@/stores/auth";
import AlertsView from "@/views/AlertsView.vue";
import { ADMIN, mockApi, mountApp, OBSERVER } from "./helpers";

const T0 = Date.parse("2026-12-10T10:00:00Z");

const OPEN: AlertItem = {
  id: "0190a0b2-0000-7000-8000-0000000000f1",
  event: "node_unreachable",
  severity: "high",
  kind: "lasting",
  status: "open",
  params: { node: "node-example", since: "2026-12-10T09:00:00+00:00" },
  node_id: null,
  stack_id: null,
  operation_id: null,
  occurrences: 3,
  created_at: "2026-12-10T09:10:00Z",
  last_seen_at: "2026-12-10T09:50:00Z",
  closed_at: null,
  closed_by: null,
  unread: true,
  delivery_failed: false,
};

const SUMMARY_NOTICE: AlertItem = {
  ...OPEN,
  id: "0190a0b2-0000-7000-8000-0000000000f2",
  event: "round_summary",
  severity: "info",
  kind: "one_shot",
  status: "closed",
  params: {
    round: "nightly-example",
    succeeded: 1,
    failed: 1,
    skipped: 1,
    duration_s: 95,
    stacks_succeeded: ["app-example (60 s / 12 s)"],
    stacks_failed: ["db-example (20 s / 20 s)"],
    stacks_skipped: ["web-example (0 s / 0 s)"],
  },
  occurrences: 1,
  closed_at: "2026-12-10T09:10:00Z",
  closed_by: "system",
  unread: false,
};

const DETAIL: AlertDetail = {
  ...OPEN,
  delivery_failed: true,
  deliveries: [
    {
      channel_id: "c1",
      channel_name: "telegram-example",
      channel_kind: "telegram",
      kind: "open",
      status: "failed",
      attempts: 4,
      last_error: "http_502",
      sent_at: null,
      created_at: "2026-12-10T09:10:00Z",
    },
  ],
};

const TELEGRAM: AlertChannel = {
  id: "0190a0b2-0000-7000-8000-0000000000c1",
  name: "telegram-example",
  kind: "telegram",
  enabled: true,
  language: "it",
  min_severity: "medium",
  events: null,
  summary: { chat_id: "-100123", api_url: "https://api.telegram.org", token_set: true },
  last_sent_at: null,
  last_error: "timeout",
  last_error_at: "2026-12-10T09:00:00Z",
  failed_deliveries: 0,
  created_at: "2026-12-10T08:00:00Z",
  updated_at: "2026-12-10T08:00:00Z",
};

const WEBHOOK: AlertChannel = {
  ...TELEGRAM,
  id: "0190a0b2-0000-7000-8000-0000000000c2",
  name: "gateway-example",
  kind: "webhook",
  events: ["node_unreachable"],
  summary: {
    url_hint: "https://gateway.example.test",
    method: "POST",
    headers: ["X-Api-Key"],
    body_format: "json",
    body_template: '{"t": "{{title}}"}',
    hmac_set: true,
  },
  last_error: null,
};

const EVENTS = [
  { id: "node_unreachable", severity: "high", kind: "lasting" },
  { id: "stack_needs_choice", severity: "medium", kind: "one_shot" },
  { id: "stack_scheduled", severity: "info", kind: "one_shot" },
  { id: "round_summary", severity: "info", kind: "one_shot" },
];

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval", "Date"], now: T0 });
  Object.defineProperty(document, "visibilityState", { configurable: true, get: () => "visible" });
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

function baseApi(extra: Record<string, unknown> = {}) {
  return mockApi({
    "GET /alerts": (call) => ({
      body: { items: call.query.get("state") === "closed" ? [SUMMARY_NOTICE] : [OPEN], has_more: false },
    }),
    "GET /alerts/summary": { body: { unread: 1, open: 1, open_by_severity: { high: 1 } } },
    "GET /alerts/events": { body: EVENTS },
    "GET /alerts/settings": { body: { web_url: null, retention_days: 90 } },
    "GET /alerts/channels": { body: [TELEGRAM, WEBHOOK] },
    ...(extra as object),
  } as Parameters<typeof mockApi>[0]);
}

async function mountAs(user: typeof ADMIN | typeof OBSERVER, opts: { locale?: "en" | "it"; path?: string } = {}) {
  const ctx = await mountApp(AlertsView, { path: opts.path ?? "/alerts", locale: opts.locale ?? "en" });
  useAuthStore().setUser(user);
  await flushPromises();
  return ctx;
}

async function openTab(w: VueWrapper, id: string) {
  await w.get(`[data-testid="tab-${id}"]`).trigger("click");
  await flushPromises();
}

describe("alert catalog for the central", () => {
  it("catalog.json matches the web catalogs (run ./dev alerts-catalog)", () => {
    // Tests run in web/ (./dev web-test).
    const path = resolve(process.cwd(), "../central/src/ferryway_central/notify/catalog.json");
    const exported = JSON.parse(readFileSync(path, "utf-8")) as Record<string, unknown>;
    const expected = Object.fromEntries(
      SUPPORTED_LOCALES.map((l) => {
        const { events, severities, message, catalogReasons, checkReasons, restoreReasons, migrationReasons, portainerBackupReasons, restoreTestReasons, secondCopyReasons, agentUpdateReasons, stackChoiceReasons } = messages[l]!.alerts;
        return [
          l,
          {
            events,
            severities,
            message,
            reasons: {
              backup: messages[l]!.activity.reasons,
              catalog: catalogReasons,
              check: checkReasons,
              restore: restoreReasons,
              migration: migrationReasons,
              portainer: portainerBackupReasons,
              restore_test: restoreTestReasons,
              second_copy: secondCopyReasons, agent_update: agentUpdateReasons, stack_choice: stackChoiceReasons,
            },
          },
        ];
      }),
    );
    expect(exported).toEqual(JSON.parse(JSON.stringify(expected)));
  });
});

describe("alert helpers", () => {
  it("formats parameters and fills missing ones with a dash", () => {
    const params = displayParams({ params: { stacks: ["a", "b"], n: 2, x: null, since: "2026-12-10T09:00:00Z" } }, () => "T");
    expect(params).toEqual({ stacks: "a, b", n: "2", x: "–", since: "T" });
    expect(titleParams({ params: {} }, () => "T").node).toBe("–");
  });

  it("picks the catalog variant title and explains integrity check reasons", () => {
    const known = (key: string) => key === "alerts.events.integrity_check_failed.titleCatalog" || key.startsWith("alerts.checkReasons.check_");
    const catalogAlert = { event: "integrity_check_failed" as const, params: { variant: "catalog" } };
    expect(titleKey(catalogAlert, false, known)).toBe("alerts.events.integrity_check_failed.titleCatalog");
    // No resolvedCatalog known here: the event's own text.
    expect(titleKey(catalogAlert, true, known)).toBe("alerts.events.integrity_check_failed.resolved");
    expect(titleKey({ event: "integrity_check_failed" as const, params: {} }, false, known)).toBe("alerts.events.integrity_check_failed.title");
    expect(titleKey({ event: "integrity_check_failed" as const, params: { variant: "Bad-1" } }, false, () => true)).toBe(
      "alerts.events.integrity_check_failed.title",
    );
    expect(reasonKey("integrity_check_failed", "check_errors", known)).toEqual({ key: "alerts.checkReasons.check_errors", code: "check_errors" });
    const all = () => true;
    expect(reasonKey("stack_not_restarted", "rollback_blocked", all, "migration")?.key).toBe("alerts.migrationReasons.rollback_blocked");
    expect(reasonKey("stack_not_restarted", "rollback_blocked", all, "restore")?.key).toBe("alerts.restoreReasons.rollback_blocked");
    expect(reasonKey("integrity_check_failed", "weird", known)).toEqual({ key: "alerts.message.reasonCode", code: "weird" });
    for (const l of SUPPORTED_LOCALES) {
      const ev = messages[l]!.alerts.events.integrity_check_failed;
      expect(ev.titleCatalog).toContain("{destination}");
      expect(ev.resolvedCatalog).toContain("{destination}");
    }
  });

  it("maps delivery error codes", () => {
    expect(deliveryErrorKey("http_503")).toEqual({ key: "alerts.errors.http", status: "503" });
    expect(deliveryErrorKey("telegram_refused").key).toBe("alerts.errors.telegram_refused");
    expect(deliveryErrorKey("weird").key).toBe("alerts.errors.other");
  });
});

describe("AlertsView", () => {
  it("lists open alerts in the user's language and marks them read", async () => {
    const api = baseApi({ "POST /alerts/0190a0b2-0000-7000-8000-0000000000f1/read": { body: { ...DETAIL, unread: false, deliveries: [] } } });
    const { wrapper } = await mountAs(ADMIN, { locale: "it" });
    const title = wrapper.get('[data-testid="alert-title"]').text();
    expect(title).toContain("Il nodo node-example non è raggiungibile da");
    expect(wrapper.text()).toContain("Alta");
    expect(wrapper.text()).toContain("Visto 3 volte");
    await wrapper.get('[data-testid="mark-read"]').trigger("click");
    await flushPromises();
    expect(api.find("POST", `/alerts/${OPEN.id}/read`)).toHaveLength(1);
    expect(wrapper.find('[data-testid="unread"]').exists()).toBe(false);
    // Automatic refreshes never count as activity.
    const summaries = api.find("GET", "/alerts/summary");
    expect(summaries.length).toBeGreaterThan(0);
    vi.advanceTimersByTime(30_000);
    await flushPromises();
    const background = api.find("GET", "/alerts").filter((c) => c.headers["x-ferryway-background"] === "1");
    expect(background.length).toBeGreaterThan(0);
  });

  it("shows closed notices and lets admins close a lasting alert", async () => {
    const api = baseApi({
      "POST /alerts/0190a0b2-0000-7000-8000-0000000000f1/close": {
        body: { ...DETAIL, status: "closed", closed_by: "user", closed_at: "2026-12-10T10:00:00Z", deliveries: [] },
      },
    });
    const { wrapper } = await mountAs(ADMIN);
    await wrapper.get('[data-testid="close-alert"]').trigger("click");
    await flushPromises();
    expect(api.find("POST", `/alerts/${OPEN.id}/close`)).toHaveLength(1);
    await openTab(wrapper, "closed");
    expect(wrapper.get('[data-testid="alert-title"]').text()).toBe(
      "Schedule nightly-example finished in 95 s. Succeeded (1): app-example (60 s / 12 s). Failed (1): db-example (20 s / 20 s). Skipped (1): web-example (0 s / 0 s). Each stack: duration / downtime.",
    );
    expect(wrapper.find('[data-testid="close-alert"]').exists()).toBe(false);
  });

  it("hides channels and closing from observers", async () => {
    baseApi();
    const { wrapper } = await mountAs(OBSERVER);
    expect(wrapper.find('[data-testid="tab-channels"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="close-alert"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="mark-read"]').exists()).toBe(true);
  });

  it("opens the alert of a message link with its deliveries", async () => {
    const api = baseApi({
      [`GET /alerts/${OPEN.id}`]: { body: DETAIL },
      [`POST /alerts/${OPEN.id}/read`]: { body: { ...DETAIL, unread: false } },
    });
    const { wrapper } = await mountAs(ADMIN, { path: `/alerts/${OPEN.id}` });
    const focused = wrapper.get('[data-testid="focused-alert"]');
    expect(focused.text()).toContain("telegram-example");
    expect(focused.text()).toContain("Failed");
    expect(focused.text()).toContain("the receiver answered with HTTP status 502");
    expect(api.find("POST", `/alerts/${OPEN.id}/read`)).toHaveLength(1);
  });

  it("says what happened, links the operation and tells how a closed alert ended", async () => {
    const OP = "0190a0b2-0000-7000-8000-0000000000a1";
    const failed: AlertItem = {
      ...OPEN,
      id: "0190a0b2-0000-7000-8000-0000000000f3",
      event: "backup_failed",
      params: { stack: "app-example", node: "node-example", reason: "downtime_limit", operation_id: OP },
      operation_id: OP,
    };
    const catalogFailed: AlertItem = {
      ...OPEN,
      id: "0190a0b2-0000-7000-8000-0000000000f4",
      event: "catalog_copy_failed",
      params: { destination: "nas-example", reason: "something_new" },
    };
    const gone: AlertDetail = {
      ...OPEN,
      id: "0190a0b2-0000-7000-8000-0000000000f5",
      status: "closed",
      closed_by: "gone",
      closed_at: "2026-12-10T09:55:00Z",
      unread: false,
      deliveries: [{ ...DETAIL.deliveries[0]!, kind: "resolved", status: "sent", last_error: null }],
    };
    baseApi({
      "GET /alerts": (call: { query: URLSearchParams }) => ({
        body: { items: call.query.get("state") === "closed" ? [gone] : [failed, catalogFailed], has_more: false },
      }),
      [`GET /alerts/${gone.id}`]: { body: gone },
    });
    const { wrapper, router } = await mountAs(ADMIN);
    const reasons = wrapper.findAll('[data-testid="alert-reason"]').map((r) => r.text());
    expect(reasons).toContain(
      "The copy reached the downtime limit and was stopped. The stack was started again. Raise the limit for this stack if the copy needs more time.",
    );
    expect(reasons).toContain("Failure code: something_new");
    expect(wrapper.get('[data-testid="alert-operation"]').attributes("href")).toBe(`/activity/${OP}`);
    await router.push(`/alerts/${gone.id}`);
    await flushPromises();
    const focused = wrapper.get('[data-testid="focused-alert"]');
    // Not "resolved": the node was removed, so the original title and how it ended are shown.
    expect(focused.get('[data-testid="alert-title"]').text()).toContain("unreachable since");
    expect(focused.text()).toContain("Closed: no longer monitored (removed or revoked)");
    expect(focused.text()).toContain("telegram-example · Closing · Sent");
  });

  it("keeps older pages when the list refreshes in the background", async () => {
    const page = (start: number, count: number): AlertItem[] =>
      Array.from({ length: count }, (_, i) => ({
        ...OPEN,
        id: `0190a0b2-0000-7000-8000-${String(900 - start - i).padStart(12, "0")}`,
      }));
    const api = baseApi({
      "GET /alerts": (call: { query: URLSearchParams }) => {
        if (call.query.get("before")) return { body: { items: page(50, 30), has_more: false } };
        const limit = Number(call.query.get("limit") ?? 50);
        return { body: { items: page(0, Math.min(limit, 80)), has_more: limit < 80 } };
      },
    });
    const { wrapper } = await mountAs(ADMIN);
    expect(wrapper.findAll('[data-testid="alert-title"]')).toHaveLength(50);
    await wrapper.get('[data-testid="load-more"]').trigger("click");
    await flushPromises();
    expect(wrapper.findAll('[data-testid="alert-title"]')).toHaveLength(80);
    vi.advanceTimersByTime(30_000);
    await flushPromises();
    const polls = api.find("GET", "/alerts").filter((c) => c.headers["x-ferryway-background"] === "1");
    expect(polls.at(-1)?.query.get("limit")).toBe("80");
    expect(wrapper.findAll('[data-testid="alert-title"]')).toHaveLength(80);
    expect(wrapper.find('[data-testid="load-more"]').exists()).toBe(false);
  });

  it("points only the selected tab to its panel", async () => {
    baseApi();
    const { wrapper } = await mountAs(ADMIN);
    const panel = wrapper.get('[role="tabpanel"]');
    expect(wrapper.get('[data-testid="tab-open"]').attributes("aria-controls")).toBe(panel.attributes("id"));
    expect(wrapper.get('[data-testid="tab-closed"]').attributes("aria-controls")).toBeUndefined();
    expect(wrapper.get('[data-testid="tab-channels"]').attributes("aria-controls")).toBeUndefined();
  });

  it("says when a linked alert no longer exists", async () => {
    baseApi();
    const { wrapper } = await mountAs(ADMIN, { path: "/alerts/0190a0b2-0000-7000-8000-0000000000ff" });
    expect(wrapper.text()).toContain("This alert no longer exists");
  });
});

describe("channels", () => {
  it("lists channels without secrets and sends a test", async () => {
    const api = baseApi({
      [`POST /alerts/channels/${WEBHOOK.id}/test`]: { body: { ok: false, error: "http_503" } },
    });
    const { wrapper } = await mountAs(ADMIN);
    await openTab(wrapper, "channels");
    const card = wrapper.get('[data-testid="channel-gateway-example"]');
    expect(card.text()).toContain("POST https://gateway.example.test");
    expect(wrapper.get('[data-testid="channel-telegram-example"]').text()).toContain("the receiver did not answer in time");
    await wrapper.get('[data-testid="test-gateway-example"]').trigger("click");
    await flushPromises();
    expect(api.find("POST", `/alerts/channels/${WEBHOOK.id}/test`)).toHaveLength(1);
    expect(wrapper.get('[data-testid="test-result"]').text()).toContain("HTTP status 503");
  });

  it("creates a webhook channel with its secrets", async () => {
    const api = baseApi({ "POST /alerts/channels": { status: 201, body: WEBHOOK } });
    const { wrapper } = await mountAs(ADMIN);
    await openTab(wrapper, "channels");
    await wrapper.get('[data-testid="add-channel"]').trigger("click");
    await flushPromises();
    await wrapper.get('[data-testid="channel-kind"] select, select[data-testid="channel-kind"]').setValue("webhook");
    await wrapper.get('[data-testid="channel-name"] input, input[data-testid="channel-name"]').setValue("gateway-example");
    await wrapper.get('[data-testid="webhook-url"] input, input[data-testid="webhook-url"]').setValue("https://gateway.example.test/send?key=invented");
    await wrapper.get('[data-testid="add-header"]').trigger("click");
    const row = wrapper.get('[data-testid="header-row"]');
    const inputs = row.findAll("input");
    await inputs[0]!.setValue("X-Api-Key");
    await inputs[1]!.setValue("invented-header-value");
    await wrapper.get('[data-testid="events-pick"]').setValue(true);
    // Picking starts from every event; the user unticks the ones not wanted.
    expect((wrapper.get('[data-testid="event-node_unreachable"]').element as HTMLInputElement).checked).toBe(true);
    for (const e of ["round_summary", "stack_needs_choice", "stack_scheduled"]) {
      await wrapper.get(`[data-testid="event-${e}"]`).setValue(false);
    }
    wrapper.get('[data-testid="channel-form"]').element.dispatchEvent(new Event("submit"));
    await flushPromises();
    const [call] = api.find("POST", "/alerts/channels");
    expect(call!.body).toMatchObject({
      kind: "webhook",
      name: "gateway-example",
      events: ["node_unreachable"],
      webhook: {
        url: "https://gateway.example.test/send?key=invented",
        method: "POST",
        headers: [{ name: "X-Api-Key", value: "invented-header-value" }],
      },
    });
    expect(wrapper.text()).toContain("Channel saved.");
  });

  it("keeps stored secrets when editing", async () => {
    const api = baseApi({ [`PATCH /alerts/channels/${WEBHOOK.id}`]: { body: WEBHOOK } });
    const { wrapper } = await mountAs(ADMIN);
    await openTab(wrapper, "channels");
    await wrapper.get('[data-testid="edit-gateway-example"]').trigger("click");
    await flushPromises();
    expect(wrapper.find('[data-testid="channel-kind"]').exists()).toBe(false);
    wrapper.get('[data-testid="channel-form"]').element.dispatchEvent(new Event("submit"));
    await flushPromises();
    const [call] = api.find("PATCH", `/alerts/channels/${WEBHOOK.id}`);
    const webhook = (call!.body as { webhook: Record<string, unknown> }).webhook;
    expect(webhook.url).toBeUndefined();
    expect(webhook.hmac_secret).toBeUndefined();
    expect(webhook.headers).toEqual([{ name: "X-Api-Key" }]);
    expect(webhook.body_template).toBe('{"t": "{{title}}"}');
  });

  it("sends the Telegram server explicitly, so an empty field means the public one", async () => {
    const api = baseApi({
      [`PATCH /alerts/channels/${TELEGRAM.id}`]: {
        status: 422,
        body: { detail: "x", code: "secrets_required" },
      },
    });
    const { wrapper } = await mountAs(ADMIN);
    await openTab(wrapper, "channels");
    await wrapper.get('[data-testid="edit-telegram-example"]').trigger("click");
    await flushPromises();
    wrapper.get('[data-testid="channel-form"]').element.dispatchEvent(new Event("submit"));
    await flushPromises();
    const [call] = api.find("PATCH", `/alerts/channels/${TELEGRAM.id}`);
    const telegram = (call!.body as { telegram: Record<string, unknown> }).telegram;
    expect(telegram).toEqual({ chat_id: "-100123", api_url: null });
    expect(wrapper.get('[data-testid="channel-error"]').text()).toContain("The address changed");
  });

  it("shows the reason of a refused channel", async () => {
    baseApi({ "POST /alerts/channels": { status: 422, body: { detail: "x", code: "placeholder_unknown" } } });
    const { wrapper } = await mountAs(ADMIN);
    await openTab(wrapper, "channels");
    await wrapper.get('[data-testid="add-channel"]').trigger("click");
    await flushPromises();
    wrapper.get('[data-testid="channel-form"]').element.dispatchEvent(new Event("submit"));
    await flushPromises();
    expect(wrapper.get('[data-testid="channel-error"]').text()).toBe("The body template uses a placeholder that does not exist.");
  });
});

describe("alerts badge store", () => {
  it("drops a summary that was asked for before a newer one was applied", async () => {
    baseApi();
    await mountAs(ADMIN);
    const store = useAlertsStore();
    store.set({ unread: 1, open: 1 });
    let resolveSlow: (r: Response) => void = () => undefined;
    const slow = new Promise<Response>((r) => (resolveSlow = r));
    const fetchMock = vi.fn(() => slow);
    vi.stubGlobal("fetch", fetchMock);
    const pending = store.refresh(true);
    // The user marks everything read while the poll is on its way.
    store.set({ unread: 0, open: 1 });
    resolveSlow(new Response(JSON.stringify({ unread: 5, open: 1, open_by_severity: {} }), { headers: { "Content-Type": "application/json" } }));
    await pending;
    expect(store.unread).toBe(0);
  });

  it("refreshes in the background", async () => {
    const api = baseApi();
    await mountAs(ADMIN);
    const store = useAlertsStore();
    await store.refresh(true);
    expect(store.unread).toBe(1);
    const last = api.find("GET", "/alerts/summary").at(-1)!;
    expect(last.headers["x-ferryway-background"]).toBe("1");
  });
});
