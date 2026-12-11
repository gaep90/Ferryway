import {
  Activity,
  Bell,
  CalendarClock,
  HardDrive,
  RotateCcw,
  Layers,
  LayoutDashboard,
  ScrollText,
  Server,
  Settings,
  Users,
} from "@lucide/vue";
import type { Component } from "vue";
import type { Router } from "vue-router";
import { readPref, writePref } from "./storage";

export interface NavItem {
  /** Route name: the entry is shown only when the router has it. */
  name: string;
  /** Message key of the label. */
  label: string;
  icon: Component;
  /** Also active on the pages below it (/stacks/:id for Stacks). */
  prefix: boolean;
}

export interface NavGroup {
  /** Message key of the group heading; null for the ungrouped first entry. */
  label: string | null;
  items: NavItem[];
}

/** The single list of sidebar entries, in display order. */
export const NAV: readonly NavGroup[] = [
  { label: null, items: [{ name: "overview", label: "nav.overview", icon: LayoutDashboard, prefix: false }] },
  {
    label: "nav.groups.work",
    items: [
      { name: "stacks", label: "nav.stacks", icon: Layers, prefix: true },
      { name: "schedules", label: "nav.schedules", icon: CalendarClock, prefix: true },
      { name: "activity", label: "nav.activity", icon: Activity, prefix: true },
      { name: "restore", label: "nav.restore", icon: RotateCcw, prefix: true },
    ],
  },
  {
    label: "nav.groups.infrastructure",
    items: [
      { name: "nodes", label: "nav.nodes", icon: Server, prefix: true },
      { name: "destinations", label: "nav.destinations", icon: HardDrive, prefix: true },
    ],
  },
  {
    label: "nav.groups.system",
    items: [
      { name: "alerts", label: "nav.alerts", icon: Bell, prefix: true },
      { name: "users", label: "nav.users", icon: Users, prefix: true },
      { name: "audit", label: "nav.audit", icon: ScrollText, prefix: true },
      { name: "settings", label: "nav.settings", icon: Settings, prefix: true },
    ],
  },
];

export interface VisibleItem extends NavItem {
  path: string;
}

/**
 * Entries the user can open: the route exists and its guard lets the user in (admin-only routes
 * are hidden from observers). Groups left empty are dropped.
 */
export function visibleNav(router: Router, isAdmin: boolean): { label: string | null; items: VisibleItem[] }[] {
  return NAV.map((group) => ({
    label: group.label,
    items: group.items.flatMap((item) => {
      if (!router.hasRoute(item.name)) return [];
      let target;
      try {
        target = router.resolve({ name: item.name });
      } catch {
        // A route that needs parameters (/restore/:id) is not a page the sidebar can open.
        return [];
      }
      if (target.meta.admin && !isAdmin) return [];
      return [{ ...item, path: target.path }];
    }),
  })).filter((group) => group.items.length > 0);
}

/** "page" on the entry's own page, "true" on a page below it, nothing elsewhere. */
export function currentState(item: VisibleItem, path: string): "page" | "true" | undefined {
  if (path === item.path) return "page";
  if (item.prefix && item.path !== "/" && path.startsWith(`${item.path}/`)) return "true";
  return undefined;
}

const COLLAPSED_KEY = "ferryway.sidebar";

/** Whether the sidebar is reduced to icons in this browser. */
export function readSidebarCollapsed(): boolean {
  return readPref(COLLAPSED_KEY) === "collapsed";
}

export function writeSidebarCollapsed(value: boolean): void {
  writePref(COLLAPSED_KEY, value ? "collapsed" : "expanded");
}
