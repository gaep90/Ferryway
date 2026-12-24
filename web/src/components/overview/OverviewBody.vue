<script setup lang="ts">
import { computed } from "vue";
import { useI18n } from "vue-i18n";
import type { Overview, OverviewDestination } from "@/api/overview";
import type { OverviewPrefs } from "@/api/types";
import PendingMigrations from "@/components/migration/PendingMigrations.vue";
import UiBadge from "@/components/ui/UiBadge.vue";
import { useLocale } from "@/i18n";
import { formatBytes, formatDateTime, formatDayTime, formatNumber } from "@/lib/format";
import { unreachableIds } from "@/lib/overview";
import { reasonText, runLook } from "@/lib/schedules";
import CopyCalendar from "./CopyCalendar.vue";
import NodeDocks from "./NodeDocks.vue";
import OverviewProblems from "./OverviewProblems.vue";
import StackTable from "./StackTable.vue";

/** The sections of the Overview, in the order and with the choices of `prefs`. Also the preview
 * of the settings page. */
const props = defineProps<{ data: Overview; prefs: OverviewPrefs; now: number }>();
const { t } = useI18n();
const { locale } = useLocale();

const sections = computed(() => props.prefs.sections.filter((s) => s === "stacks" || !props.prefs.hidden.includes(s)));
const unreachable = computed(() => unreachableIds(props.data));
const round = computed(() => props.data.last_round);
const num = (value: number) => formatNumber(value, locale.value);
const when = (value: string | null | undefined) => formatDateTime(value, locale.value);
const short = (value: string | null | undefined) => formatDayTime(value, props.now, locale.value);

/** Not a section to order or hide: shown only while a migration is open. */
const openMigrations = computed(() => {
  const m = props.data.migrations;
  return m && m.pending.length + m.running.length + m.attention.length > 0 ? m : null;
});

const maintenance = computed(() => {
  const m = props.data.maintenance;
  return (
    [
      ["toVerify", m.to_verify],
      ["notChecked", m.not_checked_14d],
      ["pruneFailed", m.prune_failed],
      ["unknownCopies", m.unknown_copies],
    ] as const
  ).filter(([, n]) => n > 0);
});

function spaceText(d: OverviewDestination): string {
  if (d.used_bytes === null && d.free_bytes === null) return t("overview.destinations.notReported");
  const used = d.used_bytes === null ? t("overview.destinations.unknownValue") : formatBytes(d.used_bytes, locale.value);
  if (d.free_bytes === null) return t("overview.destinations.usedOnly", { used });
  return t("overview.destinations.usedFree", { used, free: formatBytes(d.free_bytes, locale.value) });
}
/** Share of the space in use, when both ends are known. */
function usedShare(d: OverviewDestination): number | null {
  const total = d.total_bytes ?? (d.used_bytes !== null && d.free_bytes !== null ? d.used_bytes + d.free_bytes : null);
  return d.used_bytes === null || !total ? null : Math.min(100, Math.round((d.used_bytes / total) * 100));
}
</script>

<template>
  <div class="grid grid-cols-1 items-start gap-x-10 gap-y-8 md:grid-cols-2 xl:grid-cols-3">
    <section v-if="openMigrations" class="col-span-full min-w-0 text-sm" data-testid="overview-migrations">
      <h2 class="mb-2.5 text-lg font-semibold">{{ t("overview.migrations.title") }}</h2>
      <PendingMigrations :migrations="openMigrations" :now="now" />
      <RouterLink :to="{ name: 'migrations' }" class="mt-2 inline-block text-primary hover:underline">{{ t("overview.migrations.all") }}</RouterLink>
    </section>

    <template v-for="section in sections" :key="section">
      <OverviewProblems v-if="section === 'fix'" class="col-span-full" :data="data" :now="now" />

      <section v-else-if="section === 'stacks'" class="col-span-full min-w-0" :aria-label="t('overview.sections.stacks')" data-testid="overview-stacks">
        <p v-if="data.stacks.length === 0" class="rounded-xl border border-border bg-card p-5 text-sm text-muted-foreground">
          {{ data.nodes_total === 0 ? t("overview.nodes.none") : t("overview.stacks.none") }}
        </p>
        <StackTable v-else-if="prefs.view === 'table'" :stacks="data.stacks" :unreachable="unreachable" :prefs="prefs" :now="now" />
        <CopyCalendar v-else-if="prefs.view === 'calendar'" :stacks="data.stacks" :unreachable="unreachable" :days="prefs.days" :now="now" />
        <NodeDocks v-else :stacks="data.stacks" :unreachable="unreachable" :now="now" />
      </section>

      <section v-else-if="section === 'rounds'" class="min-w-0 text-sm" data-testid="overview-rounds">
        <h2 class="mb-2.5 text-lg font-semibold">{{ t("overview.sections.rounds") }}</h2>
        <p v-if="data.next_rounds.length === 0" class="text-muted-foreground">
          {{ t("overview.rounds.none") }}
          <RouterLink :to="{ name: 'schedules' }" class="text-primary hover:underline">{{ t("overview.round.toRounds") }}</RouterLink>
        </p>
        <ul v-else class="divide-y divide-border">
          <li v-for="r in data.next_rounds" :key="r.id" class="flex flex-wrap items-baseline justify-between gap-x-3 py-2 first:pt-0">
            <RouterLink :to="{ name: 'schedule', params: { id: r.id } }" class="font-medium break-words text-primary hover:underline">{{ r.name }}</RouterLink>
            <span class="text-muted-foreground" :title="when(r.at)">{{ short(r.at) }}</span>
            <span class="w-full text-muted-foreground">{{ t("overview.rounds.stacks", { n: num(r.stacks) }) }}</span>
          </li>
        </ul>
        <div class="mt-3 border-t border-border pt-3" data-testid="overview-round">
          <h3 class="font-medium">{{ t("overview.round.title") }}</h3>
          <template v-if="round">
            <p class="mt-1 flex flex-wrap items-center gap-2">
              <span v-if="round.schedule_deleted" data-testid="overview-round-name">{{ round.name }}</span>
              <RouterLink
                v-else
                :to="{ name: 'schedule', params: { id: round.schedule_id } }"
                class="text-primary hover:underline"
                data-testid="overview-round-name"
                >{{ round.name }}</RouterLink
              >
              <span v-if="round.schedule_deleted" class="text-xs text-muted-foreground" data-testid="overview-round-deleted">{{ t("overview.round.deleted") }}</span>
              <UiBadge :tone="runLook(round.status).tone" :icon="runLook(round.status).icon" data-testid="overview-round-status">
                {{ t(`schedules.status.${round.status}`) }}
              </UiBadge>
            </p>
            <p class="mt-1 text-muted-foreground">
              <template v-if="round.status === 'skipped'">
                {{ t("overview.round.plannedAt", { at: short(round.planned_at) }) }}
                <span v-if="round.reason" class="block">{{ reasonText(t, round.reason) }}</span>
              </template>
              <template v-else>
                {{ t("overview.round.endedAt", { at: short(round.finished_at ?? round.planned_at) }) }}
                <span class="block" data-testid="overview-round-counts">{{
                  t("overview.round.counts", {
                    succeeded: num(round.succeeded),
                    failed: num(round.failed + round.unknown),
                    skipped: num(round.skipped + round.cancelled),
                  })
                }}</span>
              </template>
            </p>
            <RouterLink :to="{ name: 'schedule-run', params: { id: round.id } }" class="text-primary hover:underline" data-testid="overview-round-link">{{
              t("overview.round.open")
            }}</RouterLink>
          </template>
          <p v-else class="mt-1 text-muted-foreground" data-testid="overview-round-none">{{ t("overview.round.none") }}</p>
        </div>
      </section>

      <section v-else-if="section === 'destinations'" class="min-w-0 text-sm" data-testid="overview-destinations">
        <h2 class="mb-2.5 text-lg font-semibold">{{ t("overview.sections.destinations") }}</h2>
        <p v-if="data.destinations.length === 0" class="text-muted-foreground">{{ t("overview.destinations.none") }}</p>
        <ul v-else class="divide-y divide-border">
          <li v-for="d in data.destinations" :key="d.id" class="py-2 first:pt-0">
            <span class="flex flex-wrap items-baseline justify-between gap-x-3">
              <span class="font-medium break-words">
                {{ d.name }}
                <UiBadge v-if="!d.enabled" class="ml-1">{{ t("overview.destinations.disabled") }}</UiBadge>
              </span>
              <span class="text-muted-foreground" :title="d.space_at ? when(d.space_at) : undefined" :data-testid="`overview-space-${d.id}`">{{
                spaceText(d)
              }}</span>
            </span>
            <span v-if="usedShare(d) !== null" class="mt-2 block h-1.5 overflow-hidden rounded-full bg-accent" aria-hidden="true">
              <span class="block h-full bg-cell" :style="{ width: `${usedShare(d)}%` }" />
            </span>
          </li>
        </ul>
        <RouterLink :to="{ name: 'destinations' }" class="mt-1 inline-block text-primary hover:underline">{{ t("overview.destinations.open") }}</RouterLink>
      </section>

      <section v-else class="min-w-0 text-sm" data-testid="overview-maintenance">
        <h2 class="mb-2.5 text-lg font-semibold">{{ t("overview.sections.repositories") }}</h2>
        <p v-if="maintenance.length === 0" class="text-muted-foreground" data-testid="overview-maintenance-fine">{{ t("overview.maintenance.fine") }}</p>
        <ul v-else class="space-y-1">
          <li v-for="[key, n] in maintenance" :key="key" :data-testid="`overview-maintenance-${key}`">{{ t(`overview.maintenance.${key}`, { n: num(n) }) }}</li>
        </ul>
        <RouterLink :to="{ name: 'destinations' }" class="mt-1 inline-block text-primary hover:underline">{{ t("overview.maintenance.open") }}</RouterLink>
      </section>
    </template>
  </div>
</template>
