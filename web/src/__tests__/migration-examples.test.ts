// Every example of e2e/migration-mock.ts (the states a user can meet, with the central's shapes)
// rendered in both languages: no message key, no empty subject, one first panel that says what is
// going on, and something to do or to wait for in every state that is not final.
import { flushPromises } from "@vue/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import en from "@/i18n/locales/en";
import it_ from "@/i18n/locales/it";
import { useAuthStore } from "@/stores/auth";
import MigrationView from "@/views/MigrationView.vue";
import { isFinal, isLive, shownSteps } from "@/lib/migrations";
import { statusOf } from "@/lib/migrationStatus";
import { example, exampleId, EXAMPLES } from "../../e2e/migration-mock";
import { ADMIN, mockApi, mountApp } from "./helpers";

const NOW = Date.parse("2026-12-22T09:12:00Z");
const KEY = new RegExp(`^(?:${Object.keys(en).join("|")})(?:\\.[A-Za-z0-9_-]+)+$`);

function textNodes(root: Element): string[] {
  const out: string[] = [];
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  for (let n = walker.nextNode(); n; n = walker.nextNode()) if (n.textContent?.trim()) out.push(n.textContent.trim());
  return out;
}

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval", "Date"], now: NOW });
});
afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

describe("migration examples", () => {
  for (const locale of ["en", "it"] as const) {
    for (const name of EXAMPLES) {
      it(`renders ${name} (${locale})`, async () => {
        const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
        const m = example(name, NOW);
        mockApi({ [`GET /migrations/${m.id}`]: { body: m } });
        const { wrapper: w } = await mountApp(MigrationView, { path: `/migrations/${m.id}`, locale });
        useAuthStore().setUser(ADMIN);
        await flushPromises();
        const texts = textNodes(w.element);
        expect(texts.length).toBeGreaterThan(20);
        expect(texts.filter((x) => KEY.test(x))).toEqual([]);
        expect(texts.filter((x) => /\{[a-z_]+\}|: \.|\(\)|\b(?:undefined|null|NaN)\b/i.test(x))).toEqual([]);
        const states = (locale === "en" ? en : it_).migration.states;
        expect(w.get('[data-testid="migration-state"]').text()).toBe(states[m.state]);
        expect(w.get('[data-testid="migration-status-title"]').text().length).toBeGreaterThan(5);
        expect(warn).not.toHaveBeenCalled();
        warn.mockRestore();
        w.unmount();
      });
    }
  }

  it("has no dead end: every state runs, says what to do, or is over", () => {
    const names = { from: "a", to: "b", stack: "s" };
    const fmt = { date: (s: string) => s, duration: (n: number) => String(n) };
    for (const name of EXAMPLES) {
      const m = example(name, NOW);
      const ways = Object.entries(m.can).filter(([, on]) => on);
      const status = statusOf(m, names, fmt, NOW);
      expect(isFinal(m.state) || isLive(m) || ways.length > 0, name).toBe(true);
      if (["warning", "danger"].includes(status.tone) && !isLive(m)) expect(status.next.length, name).toBeGreaterThan(0);
    }
    expect(new Set(EXAMPLES.map(exampleId)).size).toBe(EXAMPLES.length);
  });

  it("shows the step that failed at once, a finished rollback as done, and no rollback that never ran", () => {
    const states = (name: (typeof EXAMPLES)[number]) => Object.fromEntries(shownSteps(example(name, NOW)).map((s) => [s.name, s.state]));
    expect(states("rolling_back")).toMatchObject({ health: "failed", rollback: "running" });
    expect(states("rolled_back")).toMatchObject({ health: "failed", rollback: "done" });
    expect(states("rollback_failed")).toMatchObject({ health: "failed", rollback: "failed" });
    expect(states("switching")).not.toHaveProperty("rollback");
    expect(states("waiting")).not.toHaveProperty("rollback");
  });
});
