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
    expect(w.findAll('[data-testid="top-nav"]')).toHaveLength(1);
    expect(w.find('[data-testid="drawer-nav"]').exists()).toBe(false);
    expect(navNames(w)).toEqual(["overview", "stacks", "schedules", "activity", "restore", "migrations", "nodes", "portainer", "destinations", "alerts", "users", "protection", "audit", "telemetry"]);
    expect(w.findAll('[data-testid^="navgroup-"]').map((b) => b.text())).toEqual(["Work", "Infrastructure", "System"]);
    // Overview is a plain link; the groups are buttons opening their lists.
    expect(w.get('[data-testid="nav-overview"]').element.closest('[data-testid^="navpanel-"]')).toBeNull();
    expect(w.get('[data-testid="nav-stacks"]').element.closest('[data-testid="navpanel-work"]')).not.toBeNull();
    expect(w.get('[data-testid="nav-stacks"]').text()).toBe("Stacks");
    expect(w.get('[data-testid="nav-schedules"]').text()).toBe("Schedules");
    w.unmount();
  });

  it("shows the unread alerts on the right of the bar, as a number and in the link's name", async () => {
    mockApi({ "GET /alerts/summary": { body: { unread: 3, open: 4, open_by_severity: {} } } });
    const { wrapper: w } = await mountShell(ADMIN);
    await vi.waitFor(() => expect(w.find('[data-testid="alerts-badge"]').exists()).toBe(true));
    const link = () => w.get('[data-testid="alerts-link"]');
    expect(link().attributes("href")).toBe("/alerts");
    expect(w.get('[data-testid="alerts-badge"]').text()).toBe("3");
    expect(w.get('[data-testid="alerts-badge"]').attributes("aria-hidden")).toBe("true");
    // The accessible name carries the count (not colour or a bare number).
    expect(link().text()).toBe("Alerts3, 3 unread");
    expect(w.get('[data-testid="alerts-unread"]').classes()).toContain("sr-only");
    // Outside the main navigation, so the Alerts entry of the System list stays a plain entry.
    expect(link().element.closest('[data-testid="top-nav"]')).toBeNull();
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
      "migrations",
      "nodes",
      "portainer",
      "destinations",
      "alerts",
      "users",
      "protection",
      "audit",
      "telemetry",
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
    // The group holding the current page is marked too.
    expect(w.get('[data-testid="navgroup-work"]').attributes("data-active")).toBe("true");
    expect(w.get('[data-testid="navgroup-work"]').classes()).toContain("text-primary-ink");
    expect(w.get('[data-testid="navgroup-system"]').attributes("data-active")).toBeUndefined();
    await router.push("/stacks/0190a0b2-0000-7000-8000-00000000aaaa");
    await flushPromises();
    expect(stacks().attributes("aria-current")).toBe("true");
    expect(stacks().classes()).toContain("font-semibold");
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

  it("drops the choice of the old collapsible sidebar, also when storage is blocked", async () => {
    window.localStorage.setItem("ferryway.sidebar", "collapsed");
    const first = await mountShell(ADMIN);
    expect(window.localStorage.getItem("ferryway.sidebar")).toBeNull();
    expect(first.wrapper.find('[data-testid="sidebar-toggle"]').exists()).toBe(false);
    first.wrapper.unmount();

    vi.spyOn(Storage.prototype, "removeItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    const second = await mountShell(ADMIN);
    expect(second.wrapper.find('[data-testid="top-bar"]').exists()).toBe(true);
    vi.restoreAllMocks();
    second.wrapper.unmount();
  });

  it("opens a group's list from its button, one list at a time, and closes it outside and on navigation", async () => {
    const { wrapper: w, router } = await mountShell(ADMIN);
    const button = (g: string) => w.get(`[data-testid="navgroup-${g}"]`);
    const panel = (g: string) => w.get(`[data-testid="navpanel-${g}"]`);
    expect(button("work").attributes("aria-expanded")).toBe("false");
    expect(button("work").attributes("aria-controls")).toBe(panel("work").attributes("id"));
    expect(panel("work").isVisible()).toBe(false);

    await button("work").trigger("click");
    expect(button("work").attributes("aria-expanded")).toBe("true");
    expect(panel("work").isVisible()).toBe(true);
    expect(panel("work").text()).toContain("Stacks");

    // Another group replaces it.
    await button("system").trigger("click");
    expect(panel("work").isVisible()).toBe(false);
    expect(panel("system").isVisible()).toBe(true);
    // A second click on the same button closes it.
    await button("system").trigger("click");
    expect(panel("system").isVisible()).toBe(false);

    // A click outside the navigation closes it, one inside does not.
    await button("infrastructure").trigger("click");
    panel("infrastructure").element.dispatchEvent(new MouseEvent("pointerdown", { bubbles: true }));
    await nextTick();
    expect(panel("infrastructure").isVisible()).toBe(true);
    document.body.dispatchEvent(new MouseEvent("pointerdown", { bubbles: true }));
    await nextTick();
    expect(panel("infrastructure").isVisible()).toBe(false);

    // Following a link closes it.
    await button("infrastructure").trigger("click");
    await w.get('[data-testid="nav-nodes"]').trigger("click");
    await router.push("/nodes");
    await flushPromises();
    expect(panel("infrastructure").isVisible()).toBe(false);
    expect(button("infrastructure").attributes("aria-expanded")).toBe("false");
    w.unmount();
  });

  it("moves through a list with the arrow keys, Home and End, and Escape returns to the button", async () => {
    const { wrapper: w } = await mountShell(ADMIN);
    const button = () => w.get('[data-testid="navgroup-work"]');
    const focused = () => (document.activeElement as HTMLElement | null)?.getAttribute("data-testid");
    const key = async (name: string) => {
      (document.activeElement as HTMLElement).dispatchEvent(new KeyboardEvent("keydown", { key: name, bubbles: true }));
      await flushPromises();
    };

    (button().element as HTMLElement).focus();
    await key("ArrowDown");
    expect(button().attributes("aria-expanded")).toBe("true");
    expect(focused()).toBe("nav-stacks");
    await key("ArrowDown");
    expect(focused()).toBe("nav-schedules");
    await key("End");
    expect(focused()).toBe("nav-migrations");
    await key("ArrowDown");
    expect(focused()).toBe("nav-stacks");
    await key("ArrowUp");
    expect(focused()).toBe("nav-migrations");
    await key("Home");
    expect(focused()).toBe("nav-stacks");
    await key("Escape");
    expect(button().attributes("aria-expanded")).toBe("false");
    expect(focused()).toBe("navgroup-work");

    // Arrow Up opens on the last entry; Left and Right move between the top-level entries.
    await key("ArrowUp");
    expect(focused()).toBe("nav-migrations");
    await key("Escape");
    await key("ArrowRight");
    expect(focused()).toBe("navgroup-infrastructure");
    await key("ArrowLeft");
    await key("ArrowLeft");
    expect(focused()).toBe("nav-overview");
    await key("ArrowLeft");
    expect(focused()).toBe("navgroup-system");
    w.unmount();
  });

  it("closes a list when keyboard focus leaves its group", async () => {
    const { wrapper: w } = await mountShell(ADMIN);
    await w.get('[data-testid="navgroup-work"]').trigger("click");
    const last = w.get('[data-testid="nav-migrations"]');
    await last.trigger("focusout", { relatedTarget: w.get('[data-testid="navgroup-infrastructure"]').element });
    expect(w.get('[data-testid="navpanel-work"]').isVisible()).toBe(false);
    w.unmount();
  });

  it("on a narrow screen opens the navigation in a drawer that Escape and navigation close", async () => {
    narrow();
    const { wrapper: w, router } = await mountShell(ADMIN);
    expect(w.find('[data-testid="drawer-nav"]').exists()).toBe(false);
    const open = () => w.get('[data-testid="menu-open"]');
    expect(open().attributes("aria-label")).toBe("Open menu");
    expect(open().attributes("aria-expanded")).toBe("false");
    expect(open().attributes("aria-controls")).toBeUndefined();

    await openDrawer(w);
    const drawer = () => document.querySelector('[data-testid="drawer"]');
    expect(drawer()?.getAttribute("role")).toBe("dialog");
    expect(drawer()?.querySelectorAll('[data-testid="drawer-nav"]')).toHaveLength(1);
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

describe("choosing the page already shown", () => {
  it("closes the menu of the bar", async () => {
    const { wrapper: w } = await mountShell(ADMIN, "/stacks");
    const group = w.findAll('[data-testid^="navgroup-"]').find((b) => w.find(`#${b.attributes("aria-controls")} [data-testid="nav-stacks"]`).exists())!;
    await group.trigger("click");
    expect(group.attributes("aria-expanded")).toBe("true");
    await w.get('[data-testid="nav-stacks"]').trigger("click");
    await flushPromises();
    expect(group.attributes("aria-expanded")).toBe("false");
    w.unmount();
  });

  it("closes the drawer", async () => {
    narrow();
    const { wrapper: w } = await mountShell(ADMIN, "/stacks");
    await openDrawer(w);
    await w.get('[data-testid="drawer-nav"] [data-testid="nav-stacks"]').trigger("click");
    await flushPromises();
    expect(w.find('[data-testid="drawer-nav"]').exists()).toBe(false);
    w.unmount();
  });
});
