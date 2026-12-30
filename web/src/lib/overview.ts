// The Overview's rules that are not markup: the user's choices, the days of a calendar in the
// browser's time zone, which stacks need attention.
import type { Overview, StackEvent, StackRow } from "@/api/overview";
import type { OverviewColumn, OverviewPrefs, OverviewSection, OverviewView } from "@/api/types";

export const VIEWS: readonly OverviewView[] = ["table", "calendar", "docks"];
export const SECTIONS: readonly OverviewSection[] = ["fix", "stacks", "rounds", "destinations", "repositories"];
/** In the order the table shows them. */
export const COLUMNS: readonly OverviewColumn[] = ["kind", "health", "last", "days", "next", "size"];
export const DAY_CHOICES = [7, 14, 28] as const;
/** The table's strip of days does not follow the calendar's length. */
export const STRIP_DAYS = 14;

/** The initial values, the same as the central's (`OverviewPrefs`). */
export function initialPrefs(): OverviewPrefs {
  return {
    view: "table",
    sections: [...SECTIONS],
    hidden: [],
    columns: ["kind", "health", "last", "days", "next"],
    density: "comfortable",
    grouping: "node",
    days: 14,
  };
}

export type CellState = "ok" | "skipped" | "failed" | "none";

export interface DayCell {
  /** Local date, "2027-01-13". */
  day: string;
  state: CellState;
  /** Copies that succeeded that day. */
  copies: number;
  events: StackEvent[];
}

function dayKey(date: Date): string {
  const two = (n: number) => String(n).padStart(2, "0");
  return `${date.getFullYear()}-${two(date.getMonth() + 1)}-${two(date.getDate())}`;
}

/** Noon of a local day: safe to format, whatever the change to summer time does. */
export function dayDate(day: string): Date {
  const [y, m, d] = day.split("-").map(Number);
  return new Date(y!, m! - 1, d!, 12);
}

/** The last `count` local days up to now, oldest first. */
export function lastDays(now: number, count: number): string[] {
  const today = new Date(now);
  return Array.from({ length: count }, (_, i) =>
    dayKey(new Date(today.getFullYear(), today.getMonth(), today.getDate() - (count - 1 - i), 12)),
  );
}

export function eventState(outcome: string): Exclude<CellState, "none"> {
  if (outcome === "succeeded") return "ok";
  if (outcome === "skipped" || outcome === "cancelled") return "skipped";
  // An incomplete copy and an unknown outcome are not copies to count on.
  return "failed";
}

/** One cell per day; the last outcome of the day decides its state: a copy made after a failure counts. */
export function dayCells(stack: Pick<StackRow, "history">, days: string[]): DayCell[] {
  const byDay = new Map<string, StackEvent[]>();
  for (const event of stack.history) {
    const key = dayKey(new Date(event.at));
    byDay.set(key, [...(byDay.get(key) ?? []), event]);
  }
  return days.map((day) => {
    const events = [...(byDay.get(day) ?? [])].sort((a, b) => Date.parse(a.at) - Date.parse(b.at));
    const states = events.map((e) => eventState(e.outcome));
    const state = states.at(-1) ?? "none";
    return { day, state, copies: states.filter((s) => s === "ok").length, events };
  });
}

/** Something is wrong now: ill, on a node that does not answer, or without the copy it should have. */
export function needsAttention(stack: StackRow, unreachable: ReadonlySet<string>): boolean {
  return stack.health === "unhealthy" || stack.without_recent_copy || unreachable.has(stack.node_id);
}

export interface NodeStacks {
  id: string;
  name: string;
  stacks: StackRow[];
}

/** The stacks by node, in the order the central sends them (node, then stack). */
export function byNode(stacks: StackRow[]): NodeStacks[] {
  const nodes = new Map<string, NodeStacks>();
  for (const s of stacks) {
    const node = nodes.get(s.node_id) ?? { id: s.node_id, name: s.node, stacks: [] };
    node.stacks.push(s);
    nodes.set(s.node_id, node);
  }
  return [...nodes.values()];
}

export function unreachableIds(data: Pick<Overview, "nodes_unreachable">): Set<string> {
  return new Set(data.nodes_unreachable.map((n) => n.id));
}
