import { describe, expect, it } from "vitest";
import { languageName, messages, SUPPORTED_LOCALES } from "@/i18n";

function keys(obj: object, prefix = ""): string[] {
  return Object.entries(obj).flatMap(([k, v]) =>
    v !== null && typeof v === "object" ? keys(v, `${prefix}${k}.`) : [`${prefix}${k}`],
  );
}

function lookup(obj: object, key: string): unknown {
  return key.split(".").reduce<unknown>((o, p) => (o as Record<string, unknown> | undefined)?.[p], obj);
}

describe("message catalogs", () => {
  const reference = keys(messages.en).sort();
  it("finds every catalog file, English first", () => {
    expect(SUPPORTED_LOCALES[0]).toBe("en");
    expect(SUPPORTED_LOCALES).toContain("it");
    expect(languageName("it")).toBe("Italiano");
  });

  for (const locale of SUPPORTED_LOCALES) {
    const catalog = messages[locale]!;
    it(`${locale} has exactly the English keys and no empty strings`, () => {
      expect(keys(catalog).sort()).toEqual(reference);
      const empty = keys(catalog).filter((k) => {
        const v = lookup(catalog, k);
        return typeof v !== "string" || v.trim() === "";
      });
      expect(empty).toEqual([]);
    });

    it(`${locale} uses the same placeholders as English`, () => {
      const placeholders = (s: unknown) => [...String(s).matchAll(/\{(\w+)\}/g)].map((m) => m[1]).sort();
      const different = reference.filter(
        (k) => placeholders(lookup(catalog, k)).join() !== placeholders(lookup(messages.en, k)).join(),
      );
      expect(different).toEqual([]);
    });
  }

  it("has no characters with special meaning in vue-i18n messages", () => {
    const bad = reference.filter((k) => /[@$|]/.test(String(lookup(messages.en, k))) || SUPPORTED_LOCALES.some((l) => /[@$|]/.test(String(lookup(messages[l]!, k)))));
    expect(bad).toEqual([]);
  });

  it("defines every static key used in the source", () => {
    const sources = import.meta.glob(["../**/*.vue", "../**/*.ts", "!../__tests__/**"], {
      query: "?raw",
      import: "default",
      eager: true,
    }) as Record<string, string>;
    const used = new Set<string>();
    for (const text of Object.values(sources)) {
      for (const m of text.matchAll(/\bt\(\s*["']([a-zA-Z0-9_.]+)["']/g)) used.add(m[1]!);
      for (const m of text.matchAll(/(?<!=)["'](errors\.[a-zA-Z]+)["']/g)) used.add(m[1]!);
    }
    expect(used.size).toBeGreaterThan(50);
    const missing = [...used].filter((k) => typeof lookup(messages.en, k) !== "string");
    expect(missing).toEqual([]);
  });
});
