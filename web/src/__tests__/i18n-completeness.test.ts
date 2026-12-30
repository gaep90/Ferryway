// i18n completeness (P18): both catalogs have the same keys and no empty text, and every key
// the source refers to exists in both, whether written in full (t("a.b"), te("a.b"),
// key: "a.b", label: "a.b", keypath="a.b", or any other string literal that starts with a
// catalog namespace, such as a key returned by a helper or chosen in a ternary) or built at
// run time from a fixed prefix (`a.b.${code}`, inside t() or not), in which case the prefix
// must be a group of messages in both catalogs. The code lists the helpers translate
// (operation types, reason and error codes, warnings, step names) are checked code by code.
import { describe, expect, it } from "vitest";
import { ApiError } from "@/api/client";
import en from "@/i18n/locales/en";
import it_ from "@/i18n/locales/it";
import { KNOWN_REASONS, KNOWN_TYPES, STEP_MESSAGES, STEP_NAMES, typeKey } from "@/lib/activity";
import { deliveryErrorKey } from "@/lib/alerts";
import { COUNT_FIELDS, MAINTENANCE_TYPES, REASON_CODES, reasonCodeKey } from "@/lib/maintenance";
import { codeKey } from "@/lib/errors";
import {
  CHECK_OUTCOMES,
  FAILURE_REASONS,
  MIGRATION_CHILD_TYPES,
  MIGRATION_ERROR_CODES,
  MIGRATION_STATES,
  NOT_MIGRATABLE_REASONS,
  STRETCH_STEPS,
  TARGET_REASONS,
} from "@/lib/migrations";
import { NODE_WARNINGS } from "@/lib/nodes";
import { PING_ERRORS, SCHEDULE_ERRORS, SCHEDULE_REASONS, scheduleErrorKey } from "@/lib/schedules";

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
// Any string literal shaped like a key (not a Vue attribute value such as :id="stack.id",
// which is an expression), and any template literal whose fixed start is shaped like a key
// prefix; both are kept only when they start with a catalog namespace.
const LITERAL = new RegExp(String.raw`(?<!=)["'\`](${KEY})["'\`]`, "g");
const TEMPLATE = /`([a-z][a-zA-Z0-9_]*(?:\.[a-zA-Z0-9_]+)*\.)\$\{/g;
const NAMESPACES = new Set(Object.keys(catalogs.en!));
// Literals that start with a namespace but are not message keys: operation types of the
// central (lib/activity.ts, RESTORE_CHILD_TYPES), whose keys are built from them. Each must
// still occur in the source (checked below), so the list cannot go stale.
const NOT_KEYS = new Set<string>([
  "restore.volume.create",
  "restore.network.create",
  "restore.data",
  "restore.data.check",
  "restore.images.check",
  "restore.stack.recreate",
  "restore.stack.check",
  "restore.test",
  "stack.stop",
  "stack.start",
  // Phase 2 operation types (lib/migrations.ts, MIGRATION_PARENT_TYPES and MIGRATION_CHILD_TYPES).
  "migration.precopy",
  "migration.switch",
  "migration.return",
  "migration.cleanup",
  "migration.source.check",
  "migration.check",
  "migration.copy",
  "stack.remove",
]);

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

  it("has no empty text", () => {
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

  it("defines every key-shaped literal that starts with a namespace, wherever it is written", () => {
    const literals = [...used(LITERAL)].filter(([k]) => NAMESPACES.has(k.split(".")[0]!));
    expect(literals.length).toBeGreaterThan(300);
    const missing = literals
      .filter(([k]) => !NOT_KEYS.has(k))
      .filter(([k]) => Object.values(catalogs).some((tree) => lookup(tree, k) === undefined))
      .map(([k, f]) => `${k} (${f})`);
    expect(missing).toEqual([]);
    const all = Object.values(sources).join("\n");
    expect([...NOT_KEYS].filter((k) => !all.includes(`"${k}"`))).toEqual([]);
  });

  it("has a group of messages under every key prefix built at run time, in t() or not", () => {
    const prefixes = [...used(TEMPLATE)].filter(([p]) => NAMESPACES.has(p.split(".")[0]!));
    expect(prefixes.length).toBeGreaterThan(50);
    const missing: string[] = [];
    for (const [prefix, file] of prefixes) {
      for (const [locale, tree] of Object.entries(catalogs)) {
        const group = lookup(tree, prefix.slice(0, -1));
        if (group === null || typeof group !== "object") missing.push(`${locale}: ${prefix}… (${file})`);
      }
    }
    expect(missing).toEqual([]);
  });

  it("translates every code of the lists the helpers turn into messages", () => {
    const keys: string[] = [
      ...[...KNOWN_TYPES, ...MAINTENANCE_TYPES, ...NOT_KEYS].map((type) => typeKey(type)!),
      ...REASON_CODES.map((code) => reasonCodeKey(code)!),
      ...SCHEDULE_ERRORS.map((code) => scheduleErrorKey(new ApiError(409, code))),
      ...SCHEDULE_REASONS.map((code) => `schedules.reasons.${code}`),
      ...PING_ERRORS.map((code) => `schedules.ping.errors.${code}`),
      ...STEP_NAMES.map((name) => `activity.steps.names.${name}`),
      ...STEP_MESSAGES.map((code) => `activity.steps.messages.${code}`),
      ...KNOWN_REASONS.map((code) => `activity.reasons.${code}`),
      ...[...NODE_WARNINGS, "other"].map((code) => `nodes.details.warnings.${code}`),
      ...COUNT_FIELDS.map((field) => `maintenance.retention.fields.${field}`),
      // Phase 2: migration codes.
      ...MIGRATION_CHILD_TYPES.map((type) => typeKey(type)!),
      ...Object.entries(CHECK_OUTCOMES).flatMap(([check, outcomes]) => outcomes.map((o) => `migration.checks.${check}.${o}`)),
      ...MIGRATION_STATES.map((state) => `migration.states.${state}`),
      ...FAILURE_REASONS.map((code) => `migration.failures.${code}`),
      ...STRETCH_STEPS.map((name) => `migration.stepNames.${name}`),
      ...TARGET_REASONS.map((code) => `migration.target.reasons.${code}`),
      ...NOT_MIGRATABLE_REASONS.map((code) => `migration.notMigratable.${code}`),
      ...MIGRATION_ERROR_CODES.map((code) => codeKey(new ApiError(409, code), "migration")!),
      ...["timeout", "unreachable", "tls", "redirect", "telegram_refused", "decrypt_failed", "http_500", "x"].map(
        (code) => deliveryErrorKey(code).key,
      ),
    ];
    expect(keys.length).toBeGreaterThan(80);
    const missing = keys.filter((k) => Object.values(catalogs).some((tree) => typeof lookup(tree, k) !== "string"));
    expect(missing).toEqual([]);
  });
});
