// Codes from the central (P18): every code of src/i18n/codes.json, generated from the central's
// and the agent's source by `./dev ui-codes` (central/tests/ui_codes.py), must come out of the
// helper or key template the interface uses for it as a message present in both catalogs. A
// code shown as it came, or falling back to a generic text, fails. The table below names, for
// each namespace, the lookup the screens use (helpers of src/lib where they exist, else the
// template of the view named in the comment).
import { describe, expect, it } from "vitest";
import codes from "@/i18n/codes.json";
import en from "@/i18n/locales/en";
import it_ from "@/i18n/locales/it";
import { operationReasonKey, stepNameKey, stepTexts, typeKey } from "@/lib/activity";
import { deliveryErrorKey } from "@/lib/alerts";
import { nodeWarnings } from "@/lib/nodes";
import { pingErrorKey, reasonText } from "@/lib/schedules";
import { isKnownWarning } from "@/lib/stacks";

type Tree = { [key: string]: string | Tree };
const catalogs: Record<string, Tree> = { en: en as unknown as Tree, it: it_ as unknown as Tree };

function lookup(tree: Tree, key: string): unknown {
  return key.split(".").reduce<unknown>((o, p) => (o as Record<string, unknown> | undefined)?.[p], tree);
}
const has = (key: string) => typeof lookup(catalogs.en!, key) === "string";
// A run-time "http_{}" code: one value is enough to reach its branch.
const sample = (code: string) => code.replace("{}", "503");
const prefix = (p: string) => (code: string) => `${p}.${code}`;

// namespace -> the message key the interface uses for a code (null: shown as it came).
const LOOKUP: Record<string, (code: string) => string | null> = {
  operation_types: (c) => typeKey(c),
  operation_states: prefix("activity.states"),
  step_names: (c) => stepNameKey(null, c, has),
  step_states: prefix("activity.steps.states"),
  // OperationView: a reason of any operation type (a destination change may use its own).
  operation_reasons: (c) => operationReasonKey(null, c, has),
  step_messages: (c) => {
    const [part] = stepTexts(c);
    return part?.kind === "step" ? `activity.steps.messages.${c}` : part?.kind === "reason" ? `activity.reasons.${c}` : null;
  },
  copy_kinds: prefix("backup.copies.kinds"),
  // RestoreProgressView, RestoreView.
  restore_failures: prefix("restore.failures"),
  restore_steps: prefix("restore.steps"),
  restore_modes: prefix("restore.modes"),
  // Rounds: reasonText (schedules.ts), ScheduleRunView, ScheduleDetailView.
  schedule_reasons: (c) => {
    const key = reasonText((k) => k, c);
    return key === c ? null : key;
  },
  run_statuses: prefix("schedules.status"),
  item_states: prefix("schedules.run.itemStates"),
  lane_states: prefix("schedules.run.laneStates"),
  ping_statuses: prefix("schedules.ping"),
  ping_errors: (c) => pingErrorKey(sample(c)).key,
  schedule_warnings: prefix("schedules.warnings"),
  // Alerts.
  alert_events: (c) => `alerts.events.${c}.name`,
  severities: prefix("alerts.severities"),
  delivery_errors: (c) => deliveryErrorKey(sample(c)).key,
  delivery_statuses: prefix("alerts.list.delivery"),
  channel_kinds: prefix("alerts.channels.kinds"),
  // NodeDetails (nodes.details.warnings.<code>, "other" for an unknown code).
  node_warnings: (c) => (nodeWarnings([c])[0]?.known ? `nodes.details.warnings.${c}` : null),
  // DriftExplanation: known warnings have their own text, others "other" with the code.
  stack_warnings: (c) => (isKnownWarning(c) ? `stack.drift.warnings.${c}` : null),
  destination_kinds: prefix("destinations.kinds"),
  destination_statuses: prefix("destinations.status"),
  repository_statuses: prefix("destinations.repositories.statuses"),
  destination_warnings: prefix("destinations.warnings"),
  check_outcomes: prefix("maintenance.outcomes"),
  prune_outcomes: prefix("maintenance.outcomes"),
  pass_triggers: prefix("maintenance.settings.triggers"),
  pass_states: prefix("maintenance.settings.states"),
  roles: prefix("roles"),
  audit_outcomes: prefix("audit.outcome"),
};

// Codes that are never shown to a user, with the reason (each must still be in codes.json).
const NOT_SHOWN: Record<string, Record<string, string>> = {};

describe("[P18] codes from the central", () => {
  const generated = codes as Record<string, string[]>;

  it("has a lookup for every namespace of codes.json and no stale one", () => {
    expect(Object.keys(generated).filter((ns) => !(ns in LOOKUP))).toEqual([]);
    expect(Object.keys(LOOKUP).filter((ns) => !(ns in generated))).toEqual([]);
    expect(Object.values(generated).flat().length).toBeGreaterThan(250);
  });

  it("turns every code into a message of both catalogs", () => {
    const missing: string[] = [];
    for (const [ns, list] of Object.entries(generated)) {
      for (const code of list) {
        if (NOT_SHOWN[ns]?.[code]) continue;
        const key = LOOKUP[ns]!(code);
        if (!key) {
          missing.push(`${ns}: ${code} (shown as it came)`);
          continue;
        }
        for (const [locale, tree] of Object.entries(catalogs)) {
          if (typeof lookup(tree, key) !== "string") missing.push(`${ns}: ${code} -> ${key} (${locale})`);
        }
      }
    }
    expect(missing).toEqual([]);
  });

  it("lists only codes that exist among the exceptions", () => {
    const stale = Object.entries(NOT_SHOWN).flatMap(([ns, map]) =>
      Object.keys(map).filter((c) => !generated[ns]?.includes(c)).map((c) => `${ns}: ${c}`),
    );
    expect(stale).toEqual([]);
  });

  it("names the HTTP status of a ping error and keeps the other codes", () => {
    expect(pingErrorKey("http_503")).toEqual({ key: "schedules.ping.errors.http", params: { status: "503" } });
    expect(pingErrorKey("tls").key).toBe("schedules.ping.errors.tls");
    expect(pingErrorKey("something_new").key).toBe("schedules.ping.errors.other");
    expect(operationReasonKey("destination.change", "interrupted", has)).toBe("activity.changeReasons.interrupted");
    expect(operationReasonKey("backup", "interrupted", has)).toBe("activity.reasons.interrupted");
  });
});
