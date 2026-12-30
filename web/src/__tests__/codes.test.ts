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
import { ApiError } from "@/api/client";
import { backupErrorKey, backupWarning, operationReasonKey, stepNameKey, stepTexts, typeKey } from "@/lib/activity";
import { apiErrorKey, deliveryErrorKey } from "@/lib/alerts";
import { destinationErrorKey, oldCopiesErrorKey } from "@/lib/destinations";
import { type ErrorContext, errorKey } from "@/lib/errors";
import { maintenanceErrorKey, reasonCodeKey, reasonMessage } from "@/lib/maintenance";
import { failureKey } from "@/lib/migrations";
import { nodeWarnings } from "@/lib/nodes";
import { catalogCopyErrorKey, installationErrorKey } from "@/lib/recovery";
import { portainerErrorKey, refusalKey } from "@/lib/restores";
import { agentUpdateErrorKey } from "@/lib/nodes";
import { restoreTestErrorKey } from "@/lib/restoreTests";
import { browseErrorKey } from "@/lib/browseCopy";
import { secondErrorKey } from "@/lib/secondDestination";
import { pingErrorKey, reasonText, scheduleErrorKey } from "@/lib/schedules";
import { resumePoint } from "@/lib/setupSteps";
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
// An API error code through the helper its screens use. The status is one no helper knows, so a
// code without a text of its own comes out as "errors.unknown" (never as the message of a
// status, which would hide the gap).
const apiError = (helper: (err: unknown) => string) => (code: string) => {
  const key = helper(new ApiError(418, sample(code)));
  return key === "errors.unknown" ? null : key;
};
const inContext = (context: ErrorContext) => apiError((err) => errorKey(err, context));

// namespace -> the message key the interface uses for a code (null: shown as it came).
const LOOKUP: Record<string, (code: string) => string | null> = {
  operation_types: (c) => typeKey(c),
  operation_states: prefix("activity.states"),
  step_names: (c) => stepNameKey(null, c, has),
  step_states: prefix("activity.steps.states"),
  // OperationView: a reason of any operation type (a destination change may use its own; a
  // stretch of a migration has the migration's texts).
  operation_reasons: (c) => operationReasonKey(null, c, has) ?? (has(failureKey(c)) ? failureKey(c) : null),
  // The same page for a restore, its operations on the node, and the stops and starts of a stack.
  restore_operation_reasons: (c) => operationReasonKey("restore.data", c, has),
  stack_operation_reasons: (c) => operationReasonKey("stack.stop", c, has),
  child_problems: (c) => operationReasonKey("stack.stop", c, has),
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
  // API errors, by the area of the central that raises them (API_AREAS in ui_codes.py).
  api_errors_access: inContext("generic"),
  api_errors_nodes: inContext("generic"),
  // PortainerSettings; PortainerBackups for the backup of the configuration.
  api_errors_portainer: (c) => inContext("portainer")(c) ?? inContext("portainerBackup")(c),
  api_errors_stacks: inContext("nodeOperation"),
  // ChannelsPanel, ChannelDialog, AlertsView: apiErrorKey, then errorKey.
  api_errors_alerts: (c) => apiErrorKey(c) ?? inContext("generic")(c),
  api_errors_destinations: apiError((err) => destinationErrorKey(err)),
  api_errors_old_copies: apiError(oldCopiesErrorKey),
  api_errors_backup: apiError((err) => backupErrorKey(err)),
  api_errors_schedules: apiError(scheduleErrorKey),
  api_errors_maintenance: apiError(maintenanceErrorKey),
  api_errors_restores: inContext("restore"),
  api_errors_migration: inContext("migration"),
  // StackRestoreTests, RestoreTestSettings; the alert, OperationView.
  api_errors_restore_tests: apiError(restoreTestErrorKey),
  api_errors_browse: apiError(browseErrorKey),
  api_errors_second_destination: apiError(secondErrorKey),
  second_copy_reasons: (c) => operationReasonKey("copy.second", c, has),
  restore_test_reasons: (c) => operationReasonKey("restore.test", c, has),
  restore_test_blocked: prefix("restoreTest.blocked"),
  // NodesView, AgentUpdateSettings; the alert, OperationView.
  api_errors_agent_update: apiError(agentUpdateErrorKey),
  agent_update_reasons: (c) => operationReasonKey("agent.update", c, has),
  agent_update_states: prefix("nodes.update"),
  restore_test_outcomes: prefix("restoreTest.outcomes"),
  api_errors_recovery: apiError(installationErrorKey),
  backup_warnings: (c) => {
    const { key } = backupWarning(c);
    return key.endsWith(".other") ? null : key;
  },
  delivery_kinds: prefix("alerts.list.deliveryKind"),
  // AlertCard and the channel messages: REASON_GROUPS (alerts.ts).
  alert_check_reasons: prefix("alerts.checkReasons"),
  alert_restore_reasons: prefix("alerts.restoreReasons"),
  catalog_copy_errors: (c) => (has(`alerts.catalogReasons.${c}`) ? catalogCopyErrorKey(c) : null),
  // CatalogCopySettings, RestoreInstallation.
  recovery_differences: prefix("recovery.difference"),
  maintenance_reasons: reasonCodeKey,
  retention_rules: (c) => {
    const { key } = reasonMessage({ rule: c } as Parameters<typeof reasonMessage>[0]);
    return key.endsWith(".other") ? null : key;
  },
  unknown_snapshot_states: prefix("maintenance.unknown.states"),
  // RestoreProgressView, RestoresView, RestoreWizardView, CheckList.
  restore_states: prefix("restore.states"),
  restore_routes: prefix("restore.wizard.routes"),
  restore_route_reasons: prefix("restore.routeReasons"),
  restore_checks: prefix("restore.checks"),
  restore_refusals: refusalKey,
  restore_portainer_errors: portainerErrorKey,
  // StackKindLabel, DefinitionPanel, StackComponents.
  stack_kinds: prefix("stacks.kind"),
  definition_sources: prefix("stack.definition.sources"),
  locked_reasons: prefix("stack.components.locked"),
  // TestSteps, DestinationsView.
  destination_test_steps: prefix("destinations.test.steps"),
  destination_processes: prefix("destinations.process"),
  // SetupView: the wizard page a server step resumes at (an unknown step starts again at admin).
  setup_steps: (c) => {
    const { step } = resumePoint({ step: c } as Parameters<typeof resumePoint>[0]);
    return step === "admin" && c !== "admin" ? null : `setup.steps.${step}`;
  },
};

// Codes that are never shown to a user, with the reason (each must still be in codes.json).
const NOT_SHOWN: Record<string, Record<string, string>> = {
  api_errors_destinations: {
    grant_mismatch: "refuses an agent's grant while an operation is prepared; the operation shows it as its reason",
    repository_not_ready: "same: the grant of an operation, not a route of the API",
    invalid_snapshot: "a snapshot id the central itself passes to restic",
  },
  api_errors_restores: {
    repository_not_ready: "raised while a child operation is prepared; the restore shows its own failure",
  },
  // Raised inside a step of a migration, which stores its own reason (migration-codes.test.ts).
  api_errors_migration: {
    other_instance: "the step stores portainer_other_instance or a kept reason",
    portainer_ambiguous: "the operation stores it as its reason, with the migration's text",
    stack_changed: "the switch stores portainer_stack_changed",
  },
  api_errors_portainer: {
    environment_gone: "refuses to move a stack record; the switch stores recreate_failed",
    archive_too_large: "ends a run of the configuration backup, whose reasons have their text (portainer-backups.test.ts)",
  },
  restore_route_reasons: { chosen: "the user chose the route: the wizard shows no reason (RestoreWizardView)" },
  child_problems: { parent_lock: "the child waits for its parent's lock: never a final reason" },
  catalog_copy_errors: { catalog_too_new: "raised only when a catalog is read, never when one is written" },
};

describe("[P18] codes from the central", () => {
  const generated = codes as Record<string, string[]>;

  it("has a lookup for every namespace of codes.json and no stale one", () => {
    expect(Object.keys(generated).filter((ns) => !(ns in LOOKUP))).toEqual([]);
    expect(Object.keys(LOOKUP).filter((ns) => !(ns in generated))).toEqual([]);
    expect(Object.values(generated).flat().length).toBeGreaterThan(600);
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
    // A stop of a stack left on another node starts nothing again: not the backup's text.
    expect(operationReasonKey("stack.stop", "stop", has)).toBe("activity.stackReasons.stop");
    expect(operationReasonKey("backup", "stop", has)).toBe("activity.reasons.stop");
    for (const tree of Object.values(catalogs)) {
      expect(lookup(tree, "activity.stackReasons.stop")).not.toMatch(/started again|stato riavviato/);
    }
    expect(operationReasonKey("restore", "origin_stop_failed", has)).toBe("restore.failures.origin_stop_failed");
    expect(operationReasonKey("restore.data", "in_use", has)).toBe("restore.refusals.in_use");
    expect(operationReasonKey("restore.data", "cancelled", has)).toBe("activity.reasons.cancelled");
    expect(operationReasonKey("restore.data", "node_revoked", has)).toBe("activity.reasons.node_revoked");
  });

  it("names an unknown code in a sentence and keeps the names a warning carries", () => {
    expect(backupWarning("dependency_cycle:web,db")).toEqual({
      key: "activity.result.warningTexts.dependency_cycle",
      params: { names: "web, db", code: "dependency_cycle:web,db" },
    });
    expect(backupWarning("something_new").key).toBe("activity.result.warningTexts.other");
    expect(refusalKey("node_not_connected")).toBe("activity.reasons.node_not_connected");
    expect(refusalKey(null)).toBe("restore.refusals.unknown");
    expect(portainerErrorKey("key_refused")).toBe("errors.portainerKeyRejected");
    expect(portainerErrorKey("http_500")).toBe("restore.portainerErrors.other");
    expect(portainerErrorKey("something_new")).toBe("restore.portainerErrors.other");
    // The same code has another text in a restore than in the nodes' pages.
    expect(errorKey(new ApiError(422, "name_mismatch"), "restore")).toBe("errors.stackNameMismatch");
    expect(errorKey(new ApiError(422, "name_mismatch"))).toBe("errors.nodeNameMismatch");
  });
});
