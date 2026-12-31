import type { Component } from "vue";
import { ApiError } from "@/api/client";
import type { Destination } from "@/api/destinations";
import type { Candidate, RunStatus, ScheduleDetail, ScopeInput } from "@/api/schedules";
import { isKnownReason, stateLook, type Tone } from "@/lib/activity";
import { errorKey } from "@/lib/errors";

/** Rounds and runs pages refresh every 5 seconds (background requests). */
export const SCHEDULES_POLL_MS = 5000;

export const ALL_DAYS = [0, 1, 2, 3, 4, 5, 6];
export const WORK_DAYS = [0, 1, 2, 3, 4];

/** Reason codes of round runs and their items with their own text (`schedules.reasons.*`). */
export const SCHEDULE_REASONS = [
  "central_off",
  "central_stalled",
  "central_restarted",
  "stack_deleted",
  "stack_missing",
  "stack_moved",
  "stack_busy",
  "node_unreachable",
  "node_revoked",
  "schedule_deleted",
  "schedule_disabled",
  "removed_from_schedule",
  "restore_in_progress",
  "outcome_unknown",
  "queue_expired",
  "round_inactive",
  "cancelled",
  "not_found",
  "request_failed",
  "operation_missing",
  "recovery_hold",
  "start_failed",
] as const;

/** Error codes of the rounds API with their own text (`schedules.errors.*`). */
export const SCHEDULE_ERRORS = [
  "name_taken",
  "invalid_name",
  "invalid_time",
  "invalid_weekdays",
  "unknown_time_zone",
  "invalid_ping_url",
  "unknown_stack",
  "duplicate_stack",
  "too_many_stacks",
  "empty_schedule",
  "destination_required",
  "destination_disabled",
  "unknown_destination",
  "unknown_node",
  "confirm_stacks",
  "is_second_destination",
  "schedule_deleted",
  "run_in_progress",
  "recovery_hold",
  "name_mismatch",
  "finished",
] as const;

export const PING_ERRORS = ["timeout", "unreachable", "tls", "redirect", "other", "unavailable", "not_readable"] as const;

/** Message of a heartbeat ping's error code (`http_<status>` names the status). */
export function pingErrorKey(code: string | null | undefined): { key: string; params: Record<string, string> } {
  const http = /^http_(\d{3})$/.exec(code ?? "");
  if (http) return { key: "schedules.ping.errors.http", params: { status: http[1]! } };
  const known = (PING_ERRORS as readonly string[]).includes(code ?? "");
  return { key: `schedules.ping.errors.${known ? code : "other"}`, params: {} };
}

type T = (key: string, values?: Record<string, unknown>) => string;

/** Message key for an error of a rounds route. */
export function scheduleErrorKey(err: unknown): string {
  if (err instanceof ApiError && err.code && (SCHEDULE_ERRORS as readonly string[]).includes(err.code)) {
    return `schedules.errors.${err.code}`;
  }
  return errorKey(err);
}

/** Text of a reason code: the rounds' own texts, then the backup reasons, else the code. */
export function reasonText(t: T, code: string | null | undefined): string {
  if (!code) return "";
  if ((SCHEDULE_REASONS as readonly string[]).includes(code)) return t(`schedules.reasons.${code}`);
  if (isKnownReason(code)) return t(`activity.reasons.${code}`);
  return code;
}

/** Day names in the user's language, Monday first (2024-01-01 was a Monday). */
export function dayName(day: number, locale: string, style: "short" | "long" = "short"): string {
  const date = new Date(Date.UTC(2024, 0, 1 + day, 12));
  return new Intl.DateTimeFormat(locale, { weekday: style, timeZone: "UTC" }).format(date);
}

/** "Mon–Fri", "Mon, Wed, Fri" or the every-day text. */
export function daysText(t: T, days: number[], locale: string): string {
  const sorted = [...days].sort((a, b) => a - b);
  if (sorted.length === 7) return t("schedules.everyDay");
  const runs: number[][] = [];
  for (const day of sorted) {
    const last = runs[runs.length - 1];
    if (last && last[last.length - 1] === day - 1) last.push(day);
    else runs.push([day]);
  }
  return runs
    .map((r) => (r.length >= 3 ? `${dayName(r[0]!, locale)}–${dayName(r[r.length - 1]!, locale)}` : r.map((d) => dayName(d, locale)).join(", ")))
    .join(", ");
}

/** A UTC instant shown in a time zone, in the user's language. */
export function formatInZone(iso: string | null | undefined, zone: string, locale: string, withDate = true): string {
  if (!iso) return "";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  try {
    return new Intl.DateTimeFormat(locale, {
      ...(withDate ? { dateStyle: "medium" } : {}),
      timeStyle: "short",
      timeZone: zone,
    }).format(date);
  } catch {
    return iso;
  }
}

/** The browser's time zone (IANA name), or null when it cannot be told. */
export function browserZone(): string | null {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || null;
  } catch {
    return null;
  }
}

/** IANA zones known to the browser, for the zone picker (the central checks the choice). */
export function timeZones(): string[] {
  const intl = Intl as unknown as { supportedValuesOf?: (key: string) => string[] };
  try {
    const zones = intl.supportedValuesOf?.("timeZone") ?? [];
    return zones.length ? zones : ["UTC"];
  } catch {
    return ["UTC"];
  }
}

/** Status of a run as tone and icon (text is always shown next to it). */
export function runLook(status: RunStatus | string): { tone: Tone; icon: Component } {
  if (status === "partial") return { tone: "warning", icon: stateLook("unknown").icon };
  return stateLook(status);
}

/** Valid `HH:MM` (24 hours, ASCII digits), the central's rule. */
export function isTime(value: string): boolean {
  return /^(?:[01][0-9]|2[0-3]):[0-5][0-9]$/.test(value);
}

/** What the editor holds about the stacks and the destination of a schedule. */
export interface Scope {
  whole: boolean;
  nodeId: string;
  /** Empty: the destination of each stack. */
  destinationId: string;
  order: string[];
  /** Whole node: the stacks left out. */
  excluded: string[];
}

export function scopeOf(s: ScheduleDetail | null): Scope {
  return {
    whole: Boolean(s?.node_id),
    nodeId: s?.node_id ?? "",
    destinationId: s?.destination_id ?? "",
    order: s ? s.items.map((i) => i.stack_id) : [],
    excluded: (s?.excluded ?? []).map((e) => e.stack_id),
  };
}

/** Every stack of the node, on the only destination when there is one. Portainer and reverse
 * proxies start out: ticking one is the yes the central asks for. */
export function nodeScope(nodeId: string, candidates: Candidate[], destinations: Destination[], destinationId = ""): Scope {
  const mine = candidates.filter((c) => c.node_id === nodeId);
  const usable = destinations.filter((d) => d.enabled);
  return {
    whole: true,
    nodeId,
    destinationId: destinationId || (usable.length === 1 ? usable[0]!.id : ""),
    order: mine.filter((c) => !c.critical).map((c) => c.stack_id),
    excluded: mine.filter((c) => c.critical).map((c) => c.stack_id),
  };
}

export function scopeBody(s: Scope): ScopeInput {
  return {
    stack_ids: s.order,
    node_id: s.whole ? s.nodeId : null,
    destination_id: s.destinationId || null,
    excluded_stack_ids: s.whole ? s.excluded : [],
    // The editor shows why a stack is critical next to its tick: a ticked one is a yes.
    confirmed_stack_ids: s.whole ? s.order : [],
  };
}
