// i18n completeness (P18): both catalogs have the same keys and no empty text, and every key
// the source refers to exists in both, whether written in full (t("a.b"), te("a.b"),
// key: "a.b", label: "a.b", keypath="a.b") or built at run time from a fixed prefix
// (t(`a.b.${code}`)), in which case the prefix must lead to text in both catalogs.
import { describe, expect, it } from "vitest";
import en from "@/i18n/locales/en";
import it_ from "@/i18n/locales/it";

type Tree = { [key: string]: string | Tree };
const catalogs: Record<string, Tree> = { en: en as unknown as Tree, it: it_ as unknown as Tree };

function leaves(tree: Tree, prefix = ""): string[] {
  return Object.entries(tree).flatMap(([k, v]) =>
    typeof v === "string" ? [`${prefix}${k}`] : leaves(v, `${prefix}${k}.`),
  );
}

function lookup(tree: Tree, key: string): unknown {
  return key.split(".").reduce<unknown>((o, p) => (o as Record<string, unknown> | undefined)?.[p], tree);
}

const sources = import.meta.glob(["../**/*.vue", "../**/*.ts", "!../__tests__/**", "!../i18n/locales/**"], {
  query: "?raw",
  import: "default",
  eager: true,
}) as Record<string, string>;

const KEY = String.raw`[a-z][a-zA-Z0-9_]*(?:\.[a-zA-Z0-9_]+)+`;
// A full key in a place that only holds message keys.
const FULL = [
  new RegExp(String.raw`(?:\$?\bt|\bte|\btm)\(\s*["'](${KEY})["']`, "g"),
  new RegExp(String.raw`\b(?:key|label|[a-z]+Key)\s*:\s*["'](${KEY})["']`, "g"),
  new RegExp(String.raw`\bkeypath=["'](${KEY})["']`, "g"),
];
// The fixed start of a key built at run time: t(`a.b.${x}`) gives "a.b.".
const BUILT = /(?:\$?\bt|\bte)\(\s*`([a-zA-Z0-9_.]+)\$\{/g;

function used(pattern: RegExp): Map<string, string> {
  const found = new Map<string, string>();
  for (const [file, text] of Object.entries(sources)) {
    for (const m of text.matchAll(pattern)) if (!found.has(m[1]!)) found.set(m[1]!, file);
  }
  return found;
}

describe("i18n completeness", () => {
  const enKeys = leaves(catalogs.en!);
  const itKeys = leaves(catalogs.it!);

  it("has every English key in Italian and every Italian key in English", () => {
    const itSet = new Set(itKeys);
    const enSet = new Set(enKeys);
    expect(enKeys.filter((k) => !itSet.has(k))).toEqual([]);
    expect(itKeys.filter((k) => !enSet.has(k))).toEqual([]);
  });

  it("has no empty or untranslated placeholder text", () => {
    for (const [locale, tree] of Object.entries(catalogs)) {
      const empty = leaves(tree).filter((k) => String(lookup(tree, k)).trim() === "");
      expect(empty, locale).toEqual([]);
    }
  });

  it("defines in both catalogs every full key used in the source", () => {
    const keys = new Map<string, string>();
    for (const pattern of FULL) for (const [k, f] of used(pattern)) keys.set(k, f);
    expect(keys.size).toBeGreaterThan(300);
    const missing = [...keys]
      .filter(([k]) => Object.values(catalogs).some((tree) => typeof lookup(tree, k) !== "string"))
      .map(([k, f]) => `${k} (${f})`);
    expect(missing).toEqual([]);
  });

  it("has text under every prefix of a key built at run time", () => {
    const prefixes = used(BUILT);
    expect(prefixes.size).toBeGreaterThan(30);
    const missing: string[] = [];
    for (const [prefix, file] of prefixes) {
      for (const [locale, tree] of Object.entries(catalogs)) {
        const under = leaves(tree).filter((k) => k.startsWith(prefix) && k.length > prefix.length);
        if (under.length === 0) missing.push(`${locale}: ${prefix}… (${file})`);
      }
    }
    expect(missing).toEqual([]);
  });
});
