// Phase 2: the pure helpers of lib/migrations.ts, the error codes and the Activity names.
import { describe, expect, it } from "vitest";
import { ApiError } from "@/api/client";
import en from "@/i18n/locales/en";
import { KNOWN_TYPES, typeKey } from "@/lib/activity";
import { errorKey } from "@/lib/errors";
import {
  checksStale,
  imageItems,
  isLive,
  itemText,
  macvlanItems,
  macvlanMissing,
  MIGRATION_CHILD_TYPES,
  MIGRATION_PARENT_TYPES,
  phaseOf,
  readiness,
  reminderLines,
  rowId,
  rowParams,
  sortRows,
  summaryLines,
  waitingLong,
} from "@/lib/migrations";
import { NAV } from "@/lib/navigation";
import { migration, row } from "./migration-fixtures";

const NOW = Date.parse("2026-12-16T10:00:00Z");
const fmt = { bytes: (n: number) => `${n} B`, date: (s: string) => `date(${s})` };
const ctx = { from: "node-example-a", to: "node-example-b", stack: "app-example" };

describe("migration helpers", () => {
  it("maps every state to its wizard step, and a stopped migration to where it stopped", () => {
    const at = (state: string, patch = {}) => phaseOf(migration({ state: state as never, ...patch }));
    expect(at("checking")).toEqual({ step: 2, stopped: false });
    expect(at("ready").step).toBe(2);
    expect(at("precopying").step).toBe(3);
    expect(at("precopied").step).toBe(4);
    expect(at("switching").step).toBe(4);
    expect(at("rollback_failed").step).toBe(4);
    expect(at("pending_confirmation").step).toBe(5);
    expect(at("returned").step).toBe(5);
    // A plan cancelled at the checks stays on step 2; a failed pre-copy on step 3.
    expect(at("cancelled")).toEqual({ step: 2, stopped: true });
    expect(at("failed", { failure_step: "images" })).toEqual({ step: 3, stopped: true });
    expect(at("cancelled", { failure_step: "final_copy" })).toEqual({ step: 4, stopped: true });
    expect(at("failed", { switched_at: "2026-12-15T10:00:00Z" })).toEqual({ step: 5, stopped: true });
  });

  it("finds stale checks after 30 minutes", () => {
    expect(checksStale({ checked_at: null }, NOW)).toBe(true);
    expect(checksStale({ checked_at: new Date(NOW - 29 * 60_000).toISOString() }, NOW)).toBe(false);
    expect(checksStale({ checked_at: new Date(NOW - 31 * 60_000).toISOString() }, NOW)).toBe(true);
  });

  it("orders rows red, yellow, green and keeps the central's order inside a level", () => {
    const rows = [row("ports", "free", "green"), row("images", "copy", "yellow"), row("names", "taken", "red"), row("disk", "unknown", "yellow")];
    expect(sortRows(rows).map(rowId)).toEqual(["names.taken", "images.copy", "disk.unknown", "ports.free"]);
  });

  it("lists what blocks: red rows, unaccepted or changed yellows, macvlan choices, stale and pending checks", () => {
    const checkedAt = new Date(NOW - 60_000).toISOString();
    const m = migration({
      checked_at: checkedAt,
      checks: [
        row("macvlan", "parent_missing", "red", { items: [{ network: "lan-example", parent: "eth1", candidates: ["enp2s0", "enp3s0"] }] }),
        row("images", "copy", "yellow", { items: [{ reference: "registry.example.test/app:1", size: 1024, services: ["web"] }] }),
        row("disk", "unknown", "yellow"),
      ],
      choices: { accepted: ["disk.unknown"], macvlan_parents: {} },
    });
    const r = readiness(m, NOW);
    expect(r.ok).toBe(false);
    expect(r.red.map(rowId)).toEqual(["macvlan.parent_missing"]);
    expect(r.unaccepted).toEqual(["images.copy"]);
    expect(r.macvlanMissing).toEqual(["lan-example"]);
    expect(macvlanMissing({ ...m, choices: { accepted: [], macvlan_parents: { "lan-example": "enp2s0" } } })).toEqual([]);
    const ok = migration({ checked_at: checkedAt, checks: [row("disk", "unknown", "yellow")], choices: { accepted: ["disk.unknown"], macvlan_parents: {} } });
    expect(readiness(ok, NOW).ok).toBe(true);
    expect(readiness({ ...ok, checks_pending: true }, NOW).pending).toBe(true);
    expect(readiness({ ...ok, checked_at: new Date(NOW - 40 * 60_000).toISOString() }, NOW)).toMatchObject({ ok: false, stale: true });
  });

  it("reads the macvlan and image items of their rows", () => {
    const mac = row("macvlan", "parent_missing", "red", { items: [{ network: "lan-example", parent: "eth1", candidates: ["enp2s0"] }, "junk"] });
    expect(macvlanItems(mac)).toEqual([{ network: "lan-example", parent: "eth1", candidates: ["enp2s0"] }]);
    const img = row("images", "copy", "yellow", { items: ["registry.example.test/a:1", { reference: "registry.example.test/b:2", size: 10, services: ["web"] }] });
    expect(imageItems(img)).toEqual([
      { reference: "registry.example.test/a:1", size: null, services: [] },
      { reference: "registry.example.test/b:2", size: 10, services: ["web"] },
    ]);
  });

  it("turns row params into text params: lists joined, ports as port/protocol, sizes and dates formatted", () => {
    expect(itemText({ port: 8080, protocol: "udp" })).toBe("8080/udp");
    expect(itemText({ path: "/srv/app-example/data" })).toBe("/srv/app-example/data");
    const p = rowParams(row("ports", "taken", "red", { items: [{ port: 80, protocol: "tcp" }, { port: 443, protocol: "tcp" }] }), ctx, fmt);
    expect(p).toMatchObject({ items: "80/tcp, 443/tcp", from: "node-example-a", to: "node-example-b" });
    const d = rowParams(row("disk", "short", "red", { free: 5, need: 7, margin: 3 }), ctx, fmt);
    expect(d).toMatchObject({ free: "5 B", need: "7 B", margin: "3 B" });
    expect(rowParams(row("copy_source", "recent", "green", { date: "2026-12-15T01:00:00Z" }), ctx, fmt).date).toBe("date(2026-12-15T01:00:00Z)");
    // Placeholders a row does not fill stay empty, never "{items}".
    expect(rowParams(row("disk", "unknown", "yellow"), ctx, fmt).items).toBe("");
  });

  it("writes the switch summary in order, with the old pre-copy, macvlan, the agent route and the downtime limit", () => {
    const keys = (m: Parameters<typeof summaryLines>[0]) => summaryLines(m, { ...ctx, date: (s) => s }, NOW).map((l) => l.key.split(".").pop());
    const fresh = migration({ precopy: { copy_id: null, copy_time: new Date(NOW - 3600_000).toISOString(), hot: true, finished_at: null, duration_ms: null } });
    expect(keys(fresh)).toEqual(["stop", "finalCopy", "restore", "create", "health", "catalog", "keepOld", "rollback"]);
    const old = migration({
      precopy: { copy_id: null, copy_time: "2026-12-14T01:00:00Z", hot: false, finished_at: null, duration_ms: null },
      route: "agent_compose",
      max_downtime_minutes: 30,
      choices: { accepted: [], macvlan_parents: { "lan-example": "enp2s0" } },
      addresses: { old_address: null, new_address: null, ports: [], macvlan: [{ network: "lan-example", ip: "192.0.2.50" }] },
    });
    expect(keys(old)).toEqual([
      "stop",
      "finalCopyOld",
      "restore",
      "addressProbe",
      "createAgent",
      "createMacvlan",
      "health",
      "catalog",
      "keepOld",
      "rollback",
      "maxDowntime",
    ]);
  });

  it("says when every file is read with the stack stopped, and why", () => {
    const line = (m: Parameters<typeof summaryLines>[0]) => summaryLines(m, { ...ctx, date: (s) => s }, NOW).map((l) => l.key).filter((k) => k.includes("finalCopy"));
    const precopy = (hours: number) => ({ copy_id: null, copy_time: new Date(NOW - hours * 3600_000).toISOString(), hot: true, finished_at: null, duration_ms: null });
    expect(line(migration({ precopy: precopy(1), final_full_check: "first_copy" }))).toEqual(["migration.summary.finalCopyAllFirst"]);
    // Instead of "everything changed since": more than that is read.
    expect(line(migration({ precopy: precopy(30), final_full_check: "not_compared" }))).toEqual(["migration.summary.finalCopyAllNotCompared"]);
    // A reason this version does not know still says that it takes longer.
    expect(line(migration({ precopy: precopy(1), final_full_check: "later_reason" }))).toEqual(["migration.summary.finalCopyAll"]);
  });

  it("writes the reverse-proxy reminder for known, unknown, macvlan and no addresses", () => {
    const lines = (addresses: Parameters<typeof reminderLines>[0]["addresses"]) => reminderLines({ addresses }, ctx).map((l) => l.key.split(".").pop());
    const ports = [{ port: 8080, protocol: "tcp" }];
    expect(lines({ old_address: "192.0.2.10", new_address: "192.0.2.20", ports, macvlan: [] })).toEqual(["reminder"]);
    expect(lines({ old_address: "192.0.2.10", new_address: null, ports, macvlan: [] })).toEqual(["reminderNodes"]);
    expect(lines({ old_address: null, new_address: null, ports: [], macvlan: [{ network: "lan-example", ip: "192.0.2.50" }] })).toEqual(["macvlan"]);
    expect(lines({ old_address: null, new_address: null, ports, macvlan: [{ network: "lan-example", ip: "192.0.2.50" }] })).toEqual(["reminderNodes", "macvlan"]);
    expect(lines({ old_address: null, new_address: null, ports: [], macvlan: [] })).toEqual(["noPorts"]);
    expect(lines(null)).toEqual(["noPorts"]);
  });

  it("is live while checks, a stretch or a child run, and warns from the seventh day of waiting", () => {
    expect(isLive(null)).toBe(true);
    expect(isLive(migration({ state: "ready" }))).toBe(false);
    expect(isLive(migration({ state: "ready", checks_pending: true }))).toBe(true);
    expect(isLive(migration({ state: "precopying" }))).toBe(true);
    expect(isLive(migration({ state: "cancelled", steps: [{ name: "remove", state: "running", started_at: null, finished_at: null, message: null }] }))).toBe(true);
    expect(waitingLong({ state: "pending_confirmation", waiting_days: 6 })).toBe(false);
    expect(waitingLong({ state: "pending_confirmation", waiting_days: 7 })).toBe(true);
    expect(waitingLong({ state: "closed", waiting_days: 9 })).toBe(false);
  });
});

describe("migration names elsewhere", () => {
  it("names the stretches and the new agent operations in Activity", () => {
    for (const type of MIGRATION_PARENT_TYPES) expect(KNOWN_TYPES).toContain(type);
    expect(typeKey("migration.switch")).toBe("activity.types.migration_switch");
    expect(typeKey("image.export")).toBe("migration.childTypes.image_export");
    for (const type of MIGRATION_CHILD_TYPES) expect(typeKey(type)).toMatch(/^migration\.childTypes\./);
  });

  it("has one navigation entry, in the Work group after Restore", () => {
    const work = NAV.find((g) => g.label === "nav.groups.work")!;
    expect(work.items.map((i) => i.name)).toEqual(["stacks", "schedules", "activity", "restore", "migrations"]);
    expect(en.nav.migration).toBe("Migration");
  });

  it("turns the migration error codes into their texts, also outside the migration pages", () => {
    expect(errorKey(new ApiError(409, "checks_failed"), "migration")).toBe("errors.migrationChecksFailed");
    expect(errorKey(new ApiError(409, "name_mismatch"), "migration")).toBe("errors.migrationNameMismatch");
    // Elsewhere name_mismatch keeps its own meaning.
    expect(errorKey(new ApiError(409, "name_mismatch"))).toBe("errors.nodeNameMismatch");
    // A restore, a destination change or "back up now" refused by an open migration.
    expect(errorKey(new ApiError(409, "migration_open"), "restore")).toBe("errors.migrationOpen");
    expect(errorKey(new ApiError(409, "migration_in_progress"))).toBe("errors.migrationInProgress");
    expect(errorKey(new ApiError(409, "recovery_hold"), "migration")).toBe("errors.recoveryHold");
  });
});
