import { existsSync, readFileSync } from "node:fs";
import { resolve } from "node:path";
import { flushPromises, mount } from "@vue/test-utils";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import AppShell from "@/components/AppShell.vue";
import BrandIllustration from "@/components/BrandIllustration.vue";
import BrandMark from "@/components/BrandMark.vue";
import { createAppI18n } from "@/i18n";
import { ILLUSTRATIONS, illustrationUrl } from "@/lib/illustrations";
import { setTheme } from "@/lib/theme";
import { useAuthStore } from "@/stores/auth";
import ForbiddenView from "@/views/ForbiddenView.vue";
import NotFoundView from "@/views/NotFoundView.vue";
import { ADMIN, mockApi, mountApp } from "./helpers";

// The brand kit (branding/) wired into the web interface: logo and illustrations follow the
// theme (`-light` files on light backgrounds, `-dark` on dark ones), illustrations are
// decorative, and the icons and manifest named in index.html exist.

const web = process.cwd();
const i18n = () => createAppI18n("en");

beforeEach(() => {
  window.localStorage.clear();
  setTheme("light");
});
afterEach(() => {
  setTheme("light");
  window.localStorage.clear();
  document.body.replaceChildren();
});

describe("brand mark", () => {
  it("shows the symbol and the wordmark of the current theme", async () => {
    const w = mount(BrandMark, { global: { plugins: [i18n()] } });
    const symbol = () => w.get('[data-testid="brand-symbol"]');
    const wordmark = () => w.get('[data-testid="brand-wordmark"]');
    expect(symbol().attributes("src")).toContain("compact-light");
    expect(wordmark().attributes("src")).toContain("wordmark-light");
    // The wordmark names the link around it; the symbol is decorative.
    expect(wordmark().attributes("alt")).toBe("Ferryway");
    expect(symbol().attributes("alt")).toBe("");

    setTheme("dark");
    await flushPromises();
    expect(symbol().attributes("src")).toContain("compact-dark");
    expect(wordmark().attributes("src")).toContain("wordmark-dark");
  });

  it("keeps the kit's minimum sizes: symbol 32 px, wordmark at least 96 px wide", () => {
    const w = mount(BrandMark, { global: { plugins: [i18n()] } });
    expect(Number(w.get('[data-testid="brand-symbol"]').attributes("width"))).toBeGreaterThanOrEqual(32);
    expect(Number(w.get('[data-testid="brand-wordmark"]').attributes("width"))).toBeGreaterThanOrEqual(96);
  });

  it("shows only the symbol when asked, and a decorative wordmark when the name is elsewhere", () => {
    const symbolOnly = mount(BrandMark, { props: { symbol: true }, global: { plugins: [i18n()] } });
    expect(symbolOnly.find('[data-testid="brand-wordmark"]').exists()).toBe(false);
    const decorative = mount(BrandMark, { props: { decorative: true }, global: { plugins: [i18n()] } });
    expect(decorative.get('[data-testid="brand-wordmark"]').attributes("alt")).toBe("");
    expect(decorative.get('[data-testid="brand-wordmark"]').attributes("aria-hidden")).toBe("true");
  });

  it("is the home link of the sidebar: wordmark expanded, symbol with a name collapsed", async () => {
    mockApi({});
    const { wrapper: w } = await mountApp(AppShell);
    useAuthStore().setUser({ ...ADMIN, disabled: false });
    await flushPromises();
    const home = () => w.get('[data-testid="sidebar"] a[href="/"]');
    expect(home().find('[data-testid="brand-wordmark"]').attributes("alt")).toBe("Ferryway");

    await w.get('[data-testid="sidebar-toggle"]').trigger("click");
    expect(home().find('[data-testid="brand-wordmark"]').exists()).toBe(false);
    expect(home().find('[data-testid="brand-symbol"]').exists()).toBe(true);
    expect(home().attributes("aria-label")).toBe("Ferryway");
    w.unmount();
  });
});

describe("illustrations", () => {
  it("have a file for each theme", () => {
    for (const name of ILLUSTRATIONS) {
      expect(illustrationUrl(name, "light")).toContain(`${name}-light.svg`);
      expect(illustrationUrl(name, "dark")).toContain(`${name}-dark.svg`);
    }
  });

  it("are decorative and follow the theme", async () => {
    const w = mount(BrandIllustration, { props: { name: "no-nodes" } });
    const img = w.get("img");
    expect(img.attributes("alt")).toBe("");
    expect(img.attributes("aria-hidden")).toBe("true");
    expect(img.attributes("src")).toContain("no-nodes-light.svg");
    setTheme("dark");
    await flushPromises();
    expect(img.attributes("src")).toContain("no-nodes-dark.svg");
  });

  it("show on the access-denied page, in English and in Italian", async () => {
    const en = await mountApp(ForbiddenView, { path: "/forbidden" });
    expect(en.wrapper.find('[data-illustration="access-denied"]').exists()).toBe(true);
    expect(en.wrapper.get("h1").text()).toBe("Administrators only");
    expect(en.wrapper.text()).toContain("Your account is an observer");
    expect(en.wrapper.get('[data-testid="forbidden-home"]').attributes("href")).toBe("/");
    en.wrapper.unmount();

    const it_ = await mountApp(ForbiddenView, { path: "/forbidden", locale: "it" });
    expect(it_.wrapper.get("h1").text()).toBe("Solo per amministratori");
    expect(it_.wrapper.text()).toContain("Il tuo account è un osservatore");
    expect(it_.wrapper.get('[data-testid="forbidden-home"]').text()).toBe("Vai alla panoramica");
    it_.wrapper.unmount();
  });

  it("show on the page-not-found screen", async () => {
    const { wrapper: w } = await mountApp(NotFoundView, { path: "/no-such-page" });
    expect(w.find('[data-illustration="not-found"]').exists()).toBe(true);
    w.unmount();
  });
});

describe("icons and manifest", () => {
  const html = readFileSync(resolve(web, "index.html"), "utf8");

  it("are linked from index.html and exist in public/", () => {
    const hrefs = [...html.matchAll(/<link [^>]*href="\/([^"]+)"/g)].map((m) => m[1]!);
    expect(hrefs).toEqual(["favicon.ico", "favicon.svg", "apple-touch-icon.png", "manifest.webmanifest"]);
    for (const href of hrefs) expect(existsSync(resolve(web, "public", href)), href).toBe(true);
    expect(html).toContain('name="theme-color"');
  });

  it("declare the app with its install icons, maskable included", () => {
    const manifest = JSON.parse(readFileSync(resolve(web, "public/manifest.webmanifest"), "utf8")) as {
      name: string;
      theme_color: string;
      icons: { src: string; sizes: string; purpose: string }[];
    };
    expect(manifest.name).toBe("Ferryway");
    // The brand blue of the light theme (src/style.css --fw-primary).
    expect(readFileSync(resolve(web, "src/style.css"), "utf8")).toContain(`--fw-primary: ${manifest.theme_color};`);
    expect(manifest.icons.map((i) => `${i.sizes} ${i.purpose}`)).toEqual(["192x192 any", "512x512 any", "512x512 maskable"]);
    for (const icon of manifest.icons) expect(existsSync(resolve(web, "public", icon.src.slice(1))), icon.src).toBe(true);
  });
});
