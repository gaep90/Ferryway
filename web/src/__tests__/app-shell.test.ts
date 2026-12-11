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

beforeEach(() => window.localStorage.clear());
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
    expect(navNames(w)).toEqual(["overview", "stacks", "activity", "nodes", "destinations", "users", "audit", "settings"]);
    const headings = w.findAll('[role="group"]').map((g) => g.attributes("aria-labelledby"));
    expect(headings.map((id) => w.get(`[id="${id}"]`).text())).toEqual(["Work", "Infrastructure", "System"]);
    expect(w.get('[data-testid="nav-stacks"]').text()).toBe("Stacks");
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
    const toggle = first.wrapper.get('[data-testid="sidebar-toggle"]');
    expect(toggle.attributes("aria-expanded")).toBe("true");
    expect(toggle.text()).toBe("Collapse sidebar");
    await toggle.trigger("click");
    expect(toggle.attributes("aria-expanded")).toBe("false");
    expect(window.localStorage.getItem("ferryway.sidebar")).toBe("collapsed");
    const link = first.wrapper.get('[data-testid="nav-nodes"]');
    expect(link.text()).toBe("Nodes");
    expect(link.get("span").classes()).toContain("sr-only");
    expect(link.attributes("title")).toBe("Nodes");
    first.wrapper.unmount();

    const second = await mountShell(ADMIN);
    expect(second.wrapper.get('[data-testid="sidebar"]').attributes("data-collapsed")).toBe("true");
    expect(second.wrapper.get('[data-testid="sidebar-toggle"]').text()).toBe("Expand sidebar");
    second.wrapper.unmount();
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
    vi.stubGlobal(
      "matchMedia",
      vi.fn(() => ({ matches: false, addEventListener: vi.fn(), removeEventListener: vi.fn() })),
    );
    const { wrapper: w, router } = await mountShell(ADMIN);
    expect(w.find('[data-testid="sidebar-nav"]').exists()).toBe(false);
    const open = w.get('[data-testid="menu-open"]');
    expect(open.attributes("aria-label")).toBe("Open menu");
    expect(open.attributes("aria-expanded")).toBe("false");

    await open.trigger("click");
    await flushPromises();
    const drawer = () => document.querySelector('[data-testid="drawer"]');
    expect(drawer()?.getAttribute("role")).toBe("dialog");
    expect(drawer()?.querySelectorAll('[data-testid="sidebar-nav"]')).toHaveLength(1);
    expect(open.attributes("aria-expanded")).toBe("true");

    document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    await flushPromises();
    expect(drawer()).toBeNull();

    await open.trigger("click");
    await flushPromises();
    expect(drawer()).not.toBeNull();
    await router.push("/nodes");
    await flushPromises();
    await nextTick();
    expect(drawer()).toBeNull();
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
