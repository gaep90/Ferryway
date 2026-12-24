<script setup lang="ts">
import { Bell, CalendarClock, HardDrive, HeartPulse, Layers, ServerOff } from "@lucide/vue";
import { type Component, computed } from "vue";
import { useI18n } from "vue-i18n";
import type { RouteLocationRaw } from "vue-router";
import { SEVERITIES } from "@/api/alerts";
import type { Overview } from "@/api/overview";
import { useLocale } from "@/i18n";
import { formatDayTime, formatNumber, formatRelative } from "@/lib/format";
import { unreachableIds } from "@/lib/overview";
import { reasonText } from "@/lib/schedules";

/** What needs attention now, each with the page where it is dealt with. */
const props = defineProps<{ data: Overview; now: number }>();
const { t } = useI18n();
const { locale } = useLocale();

interface Problem {
  id: string;
  bad: boolean;
  icon: Component;
  title: string;
  text: string;
  to: RouteLocationRaw;
  action: string;
}

const problems = computed<Problem[]>(() => {
  const d = props.data;
  const down = unreachableIds(d);
  const num = (n: number) => formatNumber(n, locale.value);
  const out: Problem[] = [];
  for (const n of d.nodes_unreachable)
    out.push({
      id: `node-${n.id}`,
      bad: true,
      icon: ServerOff,
      title: t("overview.fix.node", { name: n.name }),
      text: n.since ? t("overview.nodes.since", { ago: formatRelative(n.since, props.now, locale.value) }) : t("overview.nodes.never"),
      to: { name: "nodes" },
      action: t("overview.nodes.open"),
    });
  for (const s of d.stacks) {
    const to = { name: "stack", params: { id: s.id } };
    if (s.health === "unhealthy" && !down.has(s.node_id))
      out.push({ id: `health-${s.id}`, bad: true, icon: HeartPulse, title: t("overview.fix.unhealthy", { name: s.name }), text: t("overview.stacks.onNode", { node: s.node }), to, action: t("overview.fix.openStack") });
    if (s.without_recent_copy)
      out.push({
        id: `copy-${s.id}`,
        bad: false,
        icon: Layers,
        title: t("overview.fix.copy", { name: s.name }),
        text: s.last_complete_copy_at
          ? t("overview.stacks.lastCopy", { at: formatDayTime(s.last_complete_copy_at, props.now, locale.value) })
          : t("overview.stacks.noCopy"),
        to,
        action: t("overview.fix.openStack"),
      });
  }
  const round = d.last_round;
  if (round && ["failed", "partial", "skipped"].includes(round.status))
    out.push({
      id: "round",
      bad: round.status === "failed",
      icon: CalendarClock,
      title: t(`overview.fix.round.${round.status as "failed" | "partial" | "skipped"}`, { name: round.name }),
      text:
        round.status === "skipped"
          ? reasonText(t, round.reason)
          : t("overview.round.counts", {
              succeeded: num(round.succeeded),
              failed: num(round.failed + round.unknown),
              skipped: num(round.skipped + round.cancelled),
            }),
      to: { name: "schedule-run", params: { id: round.id } },
      action: t("overview.round.open"),
    });
  if (d.alerts.open > 0)
    out.push({
      id: "alerts",
      bad: Boolean(d.alerts.open_by_severity.critical || d.alerts.open_by_severity.high),
      icon: Bell,
      title: t("overview.alerts.open", { n: num(d.alerts.open) }),
      text: SEVERITIES.filter((s) => d.alerts.open_by_severity[s])
        .map((s) => `${t(`alerts.severities.${s}`)}: ${num(d.alerts.open_by_severity[s]!)}`)
        .join(" · "),
      to: { name: "alerts" },
      action: t("overview.alerts.openPage"),
    });
  const m = d.maintenance;
  const rows = (
    [
      ["toVerify", m.to_verify],
      ["notChecked", m.not_checked_14d],
      ["pruneFailed", m.prune_failed],
      ["unknownCopies", m.unknown_copies],
    ] as const
  ).filter(([, n]) => n > 0);
  if (rows.length > 0)
    out.push({
      id: "maintenance",
      bad: false,
      icon: HardDrive,
      title: t("overview.maintenance.attention"),
      text: rows.map(([key, n]) => t(`overview.maintenance.${key}`, { n: num(n) })).join(" · "),
      to: { name: "destinations" },
      action: t("overview.maintenance.open"),
    });
  return out;
});
</script>

<template>
  <section v-if="problems.length > 0" aria-labelledby="overview-fix-title" data-testid="overview-fix">
    <h2 id="overview-fix-title" class="mb-2.5 text-lg font-semibold">{{ t("overview.sections.fix") }}</h2>
    <ul class="grid gap-3 lg:grid-cols-2">
      <li
        v-for="p in problems"
        :key="p.id"
        :class="['flex gap-3 rounded-xl px-4 py-3.5 text-sm', p.bad ? 'bg-danger-soft text-danger-ink' : 'bg-warning-soft text-warning-ink']"
        :data-testid="`overview-fix-${p.id}`"
      >
        <component :is="p.icon" class="mt-0.5 size-5 shrink-0" aria-hidden="true" />
        <div class="min-w-0 flex-1">
          <p class="font-semibold break-words">{{ p.title }}</p>
          <p class="break-words">{{ p.text }}</p>
          <RouterLink :to="p.to" class="mt-1 inline-block font-medium underline underline-offset-3">{{ p.action }}</RouterLink>
        </div>
      </li>
    </ul>
  </section>
</template>
