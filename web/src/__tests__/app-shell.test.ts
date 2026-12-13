import { flushPromises } from "@vue/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { defineComponent, h, nextTick } from "vue";
import AppShell from "@/components/AppShell.vue";
import { messages } from "@/i18n";
import { NAV } from "@/lib/navigation";
import { useAuthStore } from "@/stores/auth";
import { ADMIN, mockApi, mountApp, OBSERVER } from "./helpers";

const Stub = defineComponent({ render: () => h("p", "page") });

async function mountShell(user: typeof ADMIN | typeof OBSERVER, path = "/", extraRoutes: string[] = []) {
  const mounted = await mountApp(AppShell, { path });
  for (const name of extraRoutes) mounted.router.addRoute({ path: `/${name}`, name, component: Stub });
  useAuthStore().setUser({ ...user, disabled: false });
  await flushPromises();
  return mounted;
}

const navNames = (w: Awaited<ReturnType<typeof mountShell>>["wrapper"]) =>
  w.findAll('[data-testid^="nav-"]').map((a) => a.attributes("data-testid")!.slice(4));

function lookup(key: string): unknown {
  return key.split(".").reduce<unknown>((o, p) => (o as Record<string, unknown> | undefined)?.[p], messages.en);
}

function narrow() {
  vi.stubGlobal(
    "matchMedia",
    vi.fn(() => ({ matches: false, addEventListener: vi.fn(), removeEventListener: vi.fn() })),
  );
}

async function openDrawer(w: Awaited<ReturnType<typeof mountShell>>["wrapper"]) {
  // Not focused first: Safari does not focus a button on click, so focus return cannot rely on
  // whatever had focus when the drawer opened.
  (document.activeElement as HTMLElement | null)?.blur();
  await w.get('[data-testid="menu-open"]').trigger("click");
  await flushPromises();
}

beforeEach(() => {
  window.localStorage.clear();
  document.documentElement.classList.remove("dark");
});
afterEach(() => {
  vi.unstubAllGlobals();
  document.body.replaceChildren();
});

describe("application shell", () => {
  it("has a label for every entry and group", () => {
    const keys = NAV.flatMap((g) => [g.label, ...g.items.map((i) => i.label)]).filter((k): k is string => k !== null);
    expect(keys.filter((k) => typeof lookup(k) !== "string")).toEqual([]);
  });

  it("shows the groups in order and only entries whose page exists", async () => {
    const { wrapper: w } = await mountShell(ADMIN);
    expect(w.findAll('[data-testid="sidebar-nav"]')).toHaveLength(1);
    expect(navNames(w)).toEqual(["overview", "stacks", "schedules", "activity", "restore", "nodes", "destinations", "alerts", "users", "audit", "settings"]);
    const headings = w.findAll('[role="group"]').map((g) => g.attributes("aria-labelledby"));
    expect(headings.map((id) => w.get(`[id="${id}"]`).text())).toEqual(["Work", "Infrastructure", "System"]);
    expect(w.get('[data-testid="nav-stacks"]').text()).toBe("Stacks");
    expect(w.get('[data-testid="nav-schedules"]').text()).toBe("Rounds");
    w.unmount();
  });

  it("shows the unread alerts on the Alerts entry, as a number and in its name", async () => {
    mockApi({ "GET /alerts/summary": { body: { unread: 3, open: 4, open_by_severity: {} } } });
    const { wrapper: w } = await mountShell(ADMIN);
    await vi.waitFor(() => expect(w.find('[data-testid="alerts-badge"]').exists()).toBe(true));
    const link = () => w.get('[data-testid="nav-alerts"]');
    expect(w.get('[data-testid="alerts-badge"]').text()).toBe("3");
    expect(w.get('[data-testid="alerts-badge"]').attributes("aria-hidden")).toBe("true");
    // The accessible name carries the count (not colour or a bare number).
    expect(link().text()).toBe("Alerts3, 3 unread");
    expect(w.get('[data-testid="alerts-unread"]').classes()).toContain("sr-only");
    expect(w.find('[data-testid="nav-nodes"] [data-testid="alerts-badge"]').exists()).toBe(false);

    // Collapsed: a dot on the icon, the count still in the name and in the hint.
    await w.get('[data-testid="sidebar-toggle"]').trigger("click");
    await flushPromises();
    expect(w.find('[data-testid="alerts-badge"]').exists()).toBe(false);
    expect(w.get('[data-testid="alerts-dot"]').attributes("aria-hidden")).toBe("true");
    expect(w.get('[data-testid="alerts-unread"]').text()).toBe(", 3 unread");
    await link().trigger("focus");
    await flushPromises();
    await vi.waitFor(() =>
      expect(document.querySelector('[data-testid="collapsed-hint"]')?.textContent).toContain("Alerts (3 unread)"),
    );
    w.unmount();
  });

  it("on a narrow screen shows the unread alerts on the menu button", async () => {
    narrow();
    mockApi({ "GET /alerts/summary": { body: { unread: 3, open: 4, open_by_severity: {} } } });
    const { wrapper: w } = await mountShell(ADMIN);
    const open = () => w.get('[data-testid="menu-open"]');
    await vi.waitFor(() => expect(w.find('[data-testid="menu-alerts-dot"]').exists()).toBe(true));
    expect(w.get('[data-testid="menu-alerts-dot"]').attributes("aria-hidden")).toBe("true");
    expect(open().attributes("aria-label")).toBe("Open menu, 3 unread alerts");
    w.unmount();
  });

  it("shows no badge when every alert is read", async () => {
    const { calls } = mockApi({ "GET /alerts/summary": { body: { unread: 0, open: 2, open_by_severity: {} } } });
    const { wrapper: w } = await mountShell(ADMIN);
    await vi.waitFor(() => expect(calls.some((c) => c.path === "/alerts/summary")).toBe(true));
    // Background request: polling never extends the session.
    expect(calls.find((c) => c.path === "/alerts/summary")?.headers["x-ferryway-background"]).toBe("1");
    expect(w.find('[data-testid="alerts-badge"]').exists()).toBe(false);
    expect(w.find('[data-testid="alerts-unread"]').exists()).toBe(false);
    w.unmount();
  });

  it("adds Schedules, Restore and Alerts in their places once their pages exist", async () => {
    const { wrapper: w } = await mountShell(ADMIN, "/", ["alerts", "restore", "schedules"]);
    expect(navNames(w)).toEqual([
      "overview",
      "stacks",
      "schedules",
      "activity",
      "restore",
      "nodes",
      "destinations",
      "alerts",
      "users",
      "audit",
      "settings",
    ]);
    w.unmount();
  });

  it("hides from observers the entries their role cannot open", async () => {
    const { wrapper: w } = await mountShell(OBSERVER);
    expect(navNames(w)).not.toContain("audit");
    expect(navNames(w)).toContain("users");
    w.unmount();
  });

  it("marks the current entry with aria-current and weight, also on pages below it", async () => {
    const { wrapper: w, router } = await mountShell(ADMIN, "/stacks");
    const stacks = () => w.get('[data-testid="nav-stacks"]');
    expect(stacks().attributes("aria-current")).toBe("page");
    expect(stacks().classes()).toContain("font-semibold");
    expect(w.get('[data-testid="nav-overview"]').attributes("aria-current")).toBeUndefined();
    await router.push("/stacks/0190a0b2-0000-7000-8000-00000000aaaa");
    await flushPromises();
    expect(stacks().attributes("aria-current")).toBe("true");
    expect(stacks().classes()).toContain("font-semibold");
    w.unmount();
  });

  it("collapses to icons, keeps the names for assistive technology and remembers the choice", async () => {
    const first = await mountShell(ADMIN);
    const toggle = () => first.wrapper.get('[data-testid="sidebar-toggle"]');
    expect(toggle().text()).toBe("Collapse sidebar");
    // The label already says what the button does next: no aria-expanded on a sidebar that never hides.
    expect(toggle().attributes("aria-expanded")).toBeUndefined();
    expect(toggle().attributes("aria-controls")).toBeUndefined();
    await toggle().trigger("click");
    await flushPromises();
    expect(toggle().text()).toBe("Expand sidebar");
    expect(window.localStorage.getItem("ferryway.sidebar")).toBe("collapsed");
    const link = first.wrapper.get('[data-testid="nav-nodes"]');
    expect(link.text()).toBe("Nodes");
    expect(link.get("span").classes()).toContain("sr-only");
    // The name also shows beside the icon on keyboard focus, not only on hover.
    expect(document.querySelector('[data-testid="collapsed-hint"]')).toBeNull();
    await link.trigger("focus");
    await flushPromises();
    await vi.waitFor(() => expect(document.querySelector('[data-testid="collapsed-hint"]')?.textContent).toContain("Nodes"));
    first.wrapper.unmount();

    const second = await mountShell(ADMIN);
    expect(second.wrapper.get('[data-testid="sidebar"]').attributes("data-collapsed")).toBe("true");
    expect(second.wrapper.get('[data-testid="sidebar-toggle"]').text()).toBe("Expand sidebar");
    second.wrapper.unmount();
  });

  it("keeps keyboard focus on the toggle and shows hints only while collapsed", async () => {
    const { wrapper: w } = await mountShell(ADMIN);
    const toggle = () => w.get('[data-testid="sidebar-toggle"]').element as HTMLElement;
    const hint = () => document.querySelector('[data-testid="collapsed-hint"]');
    await w.get('[data-testid="nav-nodes"]').trigger("focus");
    await flushPromises();
    expect(hint()).toBeNull();
    for (const state of ["true", "false"]) {
      toggle().focus();
      toggle().click();
      await flushPromises();
      expect(w.get('[data-testid="sidebar"]').attributes("data-collapsed")).toBe(state);
      expect(document.activeElement).toBe(toggle());
    }
    w.unmount();
  });

  it("skips an entry whose route needs parameters instead of failing", async () => {
    const mounted = await mountApp(AppShell, { path: "/" });
    mounted.router.addRoute({ path: "/restore/:id", name: "restore", component: Stub });
    useAuthStore().setUser({ ...ADMIN, disabled: false });
    await flushPromises();
    expect(navNames(mounted.wrapper)).not.toContain("restore");
    expect(navNames(mounted.wrapper)).toContain("stacks");
    mounted.wrapper.unmount();
  });

  it("still works when the browser blocks storage", async () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    const { wrapper: w } = await mountShell(ADMIN);
    await w.get('[data-testid="sidebar-toggle"]').trigger("click");
    expect(w.get('[data-testid="sidebar"]').attributes("data-collapsed")).toBe("true");
    vi.restoreAllMocks();
    w.unmount();
  });

  it("on a narrow screen opens the navigation in a drawer that Escape and navigation close", async () => {
    narrow();
    const { wrapper: w, router } = await mountShell(ADMIN);
    expect(w.find('[data-testid="sidebar-nav"]').exists()).toBe(false);
    const open = () => w.get('[data-testid="menu-open"]');
    expect(open().attributes("aria-label")).toBe("Open menu");
    expect(open().attributes("aria-expanded")).toBe("false");
    expect(open().attributes("aria-controls")).toBeUndefined();

    await openDrawer(w);
    const drawer = () => document.querySelector('[data-testid="drawer"]');
    expect(drawer()?.getAttribute("role")).toBe("dialog");
    expect(drawer()?.querySelectorAll('[data-testid="sidebar-nav"]')).toHaveLength(1);
    expect(open().attributes("aria-expanded")).toBe("true");
    expect(open().attributes("aria-controls")).toBe(drawer()?.id);
    expect(document.querySelector('[data-testid="drawer-title"]')?.textContent).toContain("Ferryway menu");

    // Closing gives focus back to the menu button, not to the page body.
    document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    await flushPromises();
    expect(drawer()).toBeNull();
    await vi.waitFor(() => expect(document.activeElement).toBe(open().element));

    await openDrawer(w);
    expect(drawer()).not.toBeNull();
    await router.push("/nodes");
    await flushPromises();
    await nextTick();
    expect(drawer()).toBeNull();
    await vi.waitFor(() => expect(document.activeElement).toBe(open().element));
    w.unmount();
  });

  it("on a narrow screen opens the user menu inside the drawer", async () => {
    narrow();
    const api = mockApi({ "POST /auth/logout": { status: 204 } });
    const { wrapper: w, router } = await mountShell(ADMIN);
    await openDrawer(w);
    const drawer = () => document.querySelector('[data-testid="drawer"]');
    const menu = () => document.querySelector('[data-testid="user-menu-content"]');
    const trigger = () => drawer()!.querySelector('[data-testid="user-menu"]') as HTMLElement;

    trigger().dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
    await flushPromises();
    expect(menu()).not.toBeNull();
    (document.querySelector('[data-testid="menu-theme-dark"]') as HTMLElement).click();
    await flushPromises();
    expect(document.documentElement.classList.contains("dark")).toBe(true);
    expect(menu()).toBeNull();
    expect(drawer()).not.toBeNull();

    // The first Escape closes only the menu, the second the drawer.
    trigger().dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
    await flushPromises();
    expect(menu()).not.toBeNull();
    (document.activeElement ?? document).dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    await flushPromises();
    expect(menu()).toBeNull();
    expect(drawer()).not.toBeNull();

    trigger().dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
    await flushPromises();
    (document.querySelector('[data-testid="menu-sign-out"]') as HTMLElement).click();
    await flushPromises();
    await nextTick();
    expect(api.find("POST", "/auth/logout")).toHaveLength(1);
    expect(router.currentRoute.value.name).toBe("login");
    expect(drawer()).toBeNull();
    w.unmount();
  });

  it("keeps the language when the account does not save it, and says so", async () => {
    mockApi({ "PATCH /auth/me": { status: 500, body: { detail: "boom" } } });
    const { wrapper: w } = await mountShell(ADMIN);
    await w.get('[data-testid="user-menu"]').trigger("keydown", { key: "Enter" });
    await flushPromises();
    (document.querySelector('[data-testid="menu-lang-it"]') as HTMLElement).click();
    await flushPromises();
    expect(document.documentElement.lang).not.toBe("it");
    expect(w.get('[data-testid="nav-nodes"]').text()).toBe("Nodes");
    const alert = w.get('[data-testid="language-error"]');
    expect(alert.get('[role="alert"]').text()).toContain("The language was not saved to your account");
    await alert.get("button").trigger("click");
    expect(w.find('[data-testid="language-error"]').exists()).toBe(false);
    w.unmount();
  });

  it("offers language, theme and sign-out in the user menu", async () => {
    const api = mockApi({
      "PATCH /auth/me": { body: { ...ADMIN, language: "it" } },
      "POST /auth/logout": { status: 204 },
    });
    const { wrapper: w, router } = await mountShell(ADMIN);
    const trigger = w.get('[data-testid="user-menu"]');
    expect(trigger.text()).toContain("admin-example");
    await trigger.trigger("keydown", { key: "Enter" });
    await flushPromises();
    const menu = () => document.querySelector('[data-testid="user-menu-content"]');
    expect(menu()?.textContent).toContain("Signed in as admin-example");
    expect(menu()?.textContent).toContain("Administrator");

    (document.querySelector('[data-testid="menu-lang-it"]') as HTMLElement).click();
    await flushPromises();
    expect(api.find("PATCH", "/auth/me")[0]?.body).toEqual({ language: "it" });
    expect(document.documentElement.lang).toBe("it");
    expect(w.get('[data-testid="nav-nodes"]').text()).toBe("Nodi");

    await w.get('[data-testid="user-menu"]').trigger("keydown", { key: "Enter" });
    await flushPromises();
    (document.querySelector('[data-testid="menu-theme-dark"]') as HTMLElement).click();
    await flushPromises();
    expect(document.documentElement.classList.contains("dark")).toBe(true);
    expect(window.localStorage.getItem("ferryway.theme")).toBe("dark");

    await w.get('[data-testid="user-menu"]').trigger("keydown", { key: "Enter" });
    await flushPromises();
    (document.querySelector('[data-testid="menu-sign-out"]') as HTMLElement).click();
    await flushPromises();
    expect(api.find("POST", "/auth/logout")).toHaveLength(1);
    expect(router.currentRoute.value.name).toBe("login");
    w.unmount();
  });
});
