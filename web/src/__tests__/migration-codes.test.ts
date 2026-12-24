// Every code phase 2 can send has a text in both languages. The codes are read from where they are
// written (the protocol's enums, the agent's `stack.remove`, the central's migration package), so
// a code added there without its text fails here.
import { readdirSync, readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";
import { ApiError } from "@/api/client";
import en from "@/i18n/locales/en";
import it_ from "@/i18n/locales/it";
import { codeKey } from "@/lib/errors";
import {
  BLOCKED_BY,
  CHECK_OUTCOMES,
  CHILD_FAILURES,
  childFailureKeys,
  FAILURE_REASONS,
  failureKey,
  FULL_CHECK_LINES,
  KEPT_REASONS,
  MIGRATION_STATES,
  NOT_MIGRATABLE_REASONS,
  STRETCH_STEPS,
  TARGET_REASONS,
} from "@/lib/migrations";

const repo = (path: string) => readFileSync(resolve(process.cwd(), "..", path), "utf-8");
const PROTO = repo("proto/ferryway/agent/v1/channel.proto");
const REMOVE = repo("agent/internal/migration/remove.go");
const MODEL = repo("central/src/ferryway_central/migration/model.py");
const CHECKS = repo("central/src/ferryway_central/migration/checks.py");
const PACKAGE = resolve(process.cwd(), "../central/src/ferryway_central/migration");
const SERVICE = repo("central/src/ferryway_central/migration/service.py");
/** Every module of the central's migration package, one after the other. */
const CENTRAL = readdirSync(PACKAGE)
  .filter((f) => f.endsWith(".py"))
  .map((f) => readFileSync(resolve(PACKAGE, f), "utf-8"))
  .join("\n");
const ARRIVAL = repo("central/src/ferryway_central/migration/arrival.py");
const LEFT = repo("central/src/ferryway_central/migration/left.py");
const API = repo("central/src/ferryway_central/api/migrations.py");
const CHILDREN = repo("central/src/ferryway_central/restores/children.py");

const catalogs = { en, it: it_ } as unknown as Record<string, Record<string, unknown>>;
const text = (locale: string, key: string) => key.split(".").reduce<unknown>((o, p) => (o as Record<string, unknown> | undefined)?.[p], catalogs[locale]);
/** Codes of `codes` with no text in some language; `keys`: the texts tried for one, in order. */
const missing = (codes: Iterable<string>, keys: (code: string) => string[]) =>
  [...new Set(codes)].flatMap((code) => Object.keys(catalogs).flatMap((l) => (keys(code).some((k) => typeof text(l, k) === "string") ? [] : [`${l}: ${code}`])));

const all = (source: string, pattern: RegExp) => [...source.matchAll(pattern)].map((m) => m[1]!);
/** The body of a Python method, up to the next one of the class. */
function method(source: string, name: string): string {
  const start = source.search(new RegExp(`^    (?:async )?def ${name}\\(`, "m"));
  expect(start, name).toBeGreaterThan(-1);
  const rest = source.slice(start + 10);
  const end = rest.search(/^    (?:@|(?:async )?def )/m);
  return end < 0 ? rest : rest.slice(0, end);
}
function enumCodes(name: string, prefix: string): string[] {
  const body = new RegExp(`^enum ${name} \\{([^}]*)\\}`, "m").exec(PROTO)?.[1] ?? "";
  const codes = all(body, new RegExp(`^\\s*${prefix}_([A-Z0-9_]+) =`, "gm")).map((c) => c.toLowerCase());
  expect(codes.length, name).toBeGreaterThan(5);
  return codes.filter((c) => c !== "unspecified" && c !== "none");
}

describe("phase 2 codes have texts", () => {
  it("the agent's reasons for what it kept", () => {
    const reasons = all(REMOVE, /^\s*kept\w+\s*= "(\w+)"/gm);
    expect(reasons).toEqual(expect.arrayContaining(["not_held", "remove_failed", "in_use_outside"]));
    expect(missing([...reasons, ...KEPT_REASONS], (c) => [`migration.keptReasons.${c}`])).toEqual([]);
    expect(reasons.filter((r) => !(KEPT_REASONS as readonly string[]).includes(r))).toEqual([]);
  });

  it("the agent's failures of the operations a migration sends", () => {
    const codes = [
      ...enumCodes("MigrationFailure", "MIGRATION_FAILURE"),
      ...enumCodes("RestoreFailure", "RESTORE_FAILURE"),
      ...enumCodes("StackFailure", "STACK_FAILURE"),
    ];
    expect(missing(codes, (c) => [`migration.childFailures.${c}`])).toEqual([]);
    // A backup inside a migration keeps the backup's texts.
    expect(missing(enumCodes("BackupFailure", "BACKUP_FAILURE"), (c) => [`activity.reasons.${c}`])).toEqual([]);
  });

  it("the central's reasons for an operation it could not send or finish", () => {
    const codes = [
      ...all(CHILDREN, /return "([a-z_]+)", (?:True|False)/g),
      ...all(CHILDREN, /finalize_child\([^)]*?"([a-z_]+)"/gs),
      ...all(CHILDREN, /REJECT_REASON_\w+: "([a-z_]+)"/g),
      ...all(CHILDREN, /reason = "([a-z_]+)"/g),
    ];
    expect(codes).toEqual(expect.arrayContaining(["node_revoked", "plan_invalid", "invalid", "closed_by_admin", "timed_out"]));
    // Reasons a child only waits for are never stored as its failure, and have a text anyway.
    expect(missing([...codes.filter((c) => c !== "parent_lock"), ...CHILD_FAILURES], childFailureKeys)).toEqual([]);
  });

  it("the failures of a migration", () => {
    const declared = all(/FAILURE_REASONS = frozenset\(([\s\S]*?)\n\)/.exec(MODEL)![1]!, /"([a-z_]+)"/g);
    const calls = all(CENTRAL, /(?:self|svc)\._(?:fail|rollback|block)\(\s*mid,\s*((?:[^()]|\([^()]*\))*?)\)/g)
      // Not reasons: a step or an alert named in the call, a child's failure it is compared with.
      .map((args) => args.replace(/== "[a-z_]+"/g, "").replace(/\b(?:step|alert|portainer_error|first_failure)=[^,]*/g, ""))
      .flatMap((args) => all(args, /"([a-z_]+)"/g));
    const assigned = all(CENTRAL, /failure_reason = "([a-z_]+)"$/gm);
    const before = all(method(SERVICE, "_recheck"), /return "([a-z_]+)"/g);
    const chosen = all(method(SERVICE, "_switch_done"), /reason = "([a-z_]+)"/g);
    const codes = [...declared, ...calls, ...assigned, ...before, ...chosen, ...FAILURE_REASONS];
    expect(codes).toEqual(expect.arrayContaining(["origin_unreachable", "origin_gone", "final_copy_incomplete", "portainer_deploy_unknown", "failed"]));
    expect(missing(codes, (c) => [`migration.failures.${c}`])).toEqual([]);
    // On the way back the same codes speak of the new node.
    expect(failureKey("final_copy_failed", "copy")).toBe("migration.failures.return_copy_failed");
    expect(failureKey("origin_stop_failed", "stop_new")).toBe("migration.failures.return_stop_failed");
    expect(failureKey("origin_stop_failed", "stop")).toBe("migration.failures.origin_stop_failed");
  });

  it("why the final copy reads every file", () => {
    const codes = all(/def final_full_check[\s\S]*?\n\n\n/.exec(CENTRAL)![0], /(?:return|if found ==|else) "([a-z_]+)"/g);
    expect(new Set(codes)).toEqual(new Set(Object.keys(FULL_CHECK_LINES)));
    expect(missing(Object.keys(FULL_CHECK_LINES), (c) => [FULL_CHECK_LINES[c]!])).toEqual([]);
  });

  it("what keeps the old stack stopped after an undo", () => {
    const codes = [...all(method(SERVICE, "_blocked_by"), /: "([a-z_]+)"/g), ...all(CENTRAL, /_rollback_blocked\(([^)]*)\)/g).flatMap((args) => all(args.replace(/== "[a-z_]+"/g, ""), /"([a-z_]+)"/g))];
    expect(new Set(codes)).toEqual(new Set(BLOCKED_BY));
    expect(missing(BLOCKED_BY, (c) => [`migration.blockedBy.${c}`])).toEqual([]);
  });

  it("why a Portainer stack was not removed", () => {
    const reasons = [...all(ARRIVAL, /^AMBIGUOUS = "([a-z_]+)"/gm), ...all(/def refusal[\s\S]*?\n\n/.exec(ARRIVAL)![0], /"(portainer_[a-z_]+)"/g)];
    expect([...reasons].sort()).toEqual(["portainer_ambiguous", "portainer_other_instance", "portainer_unavailable"]);
    expect(missing(reasons, childFailureKeys)).toEqual([]);
    const kept = [...all(ARRIVAL, /^OTHER_INSTANCE = "([a-z_]+)"/gm), ...all(LEFT, /"reason": (?:o\.get\("reason"\) or )?"([a-z_]+)"/g)];
    expect(kept).toEqual(expect.arrayContaining(["other_instance", "bind", "not_removed"]));
    expect(kept.filter((r) => !(KEPT_REASONS as readonly string[]).includes(r))).toEqual([]);
  });

  it("the check rows", () => {
    const rows = [...CHECKS.matchAll(/rows\.add\(\s*"(\w+)",\s*"(\w+)"/g)].map((m) => `${m[1]}.${m[2]}`);
    // The outcomes of the images, of the space and of the parents are chosen before the row is added.
    const images = all(CHECKS, /out\[ref\] = "(\w+)"(?! if)/g).concat([...CHECKS.matchAll(/out\[ref\] = "(\w+)" if .* else "(\w+)"/g)].flatMap((m) => [m[1]!, m[2]!]));
    expect(images).toEqual(expect.arrayContaining(["digest_unavailable", "tag_moved", "pullable", "copy"]));
    const disk = [.../level, outcome = \(RED, "(\w+)"\).*\(GREEN, "(\w+)"\)/.exec(CHECKS)!].slice(1);
    const parent = [.../outcome = "(\w+)" if parents.*else "(\w+)"/.exec(CHECKS)!].slice(1);
    rows.push(...images.map((o) => `images.${o}`), ...disk.map((o) => `disk.${o}`), ...parent.map((o) => `macvlan.${o}`));
    expect(rows.length).toBeGreaterThan(30);
    expect(missing(rows, (c) => [`migration.checks.${c}`])).toEqual([]);
    const known = Object.entries(CHECK_OUTCOMES).flatMap(([check, outcomes]) => outcomes.map((o) => `${check}.${o}`));
    expect(rows.filter((r) => !known.includes(r))).toEqual([]);
    expect(missing(known, (c) => [`migration.checks.${c}`])).toEqual([]);
  });

  it("the steps of the four stretches and the states", () => {
    const steps = all(/STEPS: dict[\s\S]*?\n\}/.exec(MODEL)![0], /"([a-z_]+)"/g);
    expect(steps.filter((s) => !(STRETCH_STEPS as readonly string[]).includes(s))).toEqual([]);
    expect(missing(steps, (c) => [`migration.stepNames.${c}`])).toEqual([]);
    expect(missing(MIGRATION_STATES, (c) => [`migration.states.${c}`])).toEqual([]);
  });

  it("why a node or a stack is refused", () => {
    const targets = method(SERVICE, "targets");
    const reasons = [...all(targets, /why = "([a-z_]+)"/g), ...all(method(SERVICE, "_node_problem"), /return "([a-z_]+)"/g)]
      .map((r) => (r === "unreachable" ? "not_connected" : r));
    expect([...new Set(reasons)].filter((r) => r !== "portainer_down" && r !== "revoked").sort()).toEqual(["agent_too_old", "architecture", "not_connected"]);
    expect(reasons.filter((r) => !(TARGET_REASONS as readonly string[]).includes(r))).toEqual([]);
    expect(missing([...reasons, ...TARGET_REASONS], (c) => [`migration.target.reasons.${c}`])).toEqual([]);
    expect(missing([...all(method(SERVICE, "_migratable"), /return "([a-z_]+)"/g), ...NOT_MIGRATABLE_REASONS], (c) => [`migration.notMigratable.${c}`])).toEqual([]);
  });

  it("the refusals of the migration routes", () => {
    const codes = all(CENTRAL + API, /MigrationRefusedError\([\s\S]*?code="([a-z_]+)"/g);
    expect(codes).toEqual(expect.arrayContaining(["arrival_restart_policy", "portainer_deploying", "round_running", "portainer_other_instance"]));
    expect(missing(codes, (c) => [codeKey(new ApiError(409, c), "migration") ?? ""])).toEqual([]);
  });
});
