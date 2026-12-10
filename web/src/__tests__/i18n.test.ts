import { describe, expect, it } from "vitest";
import { messages, SUPPORTED_LOCALES } from "@/i18n";

function keys(obj: object, prefix = ""): string[] {
  return Object.entries(obj).flatMap(([k, v]) =>
    v !== null && typeof v === "object" ? keys(v, `${prefix}${k}.`) : [`${prefix}${k}`],
  );
}

describe("message catalogs", () => {
  const reference = keys(messages.en).sort();
  for (const locale of SUPPORTED_LOCALES) {
    it(`${locale} has exactly the English keys and no empty strings`, () => {
      expect(keys(messages[locale]).sort()).toEqual(reference);
      const empty = keys(messages[locale]).filter((k) => {
        const v = k.split(".").reduce<unknown>((o, p) => (o as Record<string, unknown>)[p], messages[locale]);
        return typeof v !== "string" || v.trim() === "";
      });
      expect(empty).toEqual([]);
    });
  }
});
