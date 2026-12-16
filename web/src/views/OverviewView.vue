<script setup lang="ts">
import {
  ArrowRightLeft,
  Bell,
  CalendarClock,
  CircleAlert,
  CircleHelp,
  HardDrive,
  Layers,
  LayoutDashboard,
  Server,
  ServerOff,
  Wrench,
} from "@lucide/vue";
import { computed, ref } from "vue";
import { useI18n } from "vue-i18n";
import { SEVERITIES } from "@/api/alerts";
import { type Overview, type OverviewDestination, overviewApi } from "@/api/overview";
import PendingMigrations from "@/components/migration/PendingMigrations.vue";
import AllFine from "@/components/overview/AllFine.vue";
import OverviewCard from "@/components/overview/OverviewCard.vue";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiBadge from "@/components/ui/UiBadge.vue";
import UiButton from "@/components/ui/UiButton.vue";
import { useLocale } from "@/i18n";
import { SEVERITY_TONE } from "@/lib/alerts";
import { formatBytes } from "@/lib/destinations";
import { errorKey } from "@/lib/errors";
import { formatDateTime, formatNumber, formatRelative } from "@/lib/format";
import { type PollRun, usePolling } from "@/lib/polling";
import { reasonText, runLook } from "@/lib/schedules";

/** The Overview (specification, "Panoramica"): the landing page after sign-in, every role. */
const OVERVIEW_POLL_MS = 30_000;

const { t } = useI18n();
const { locale } = useLocale();

const data = ref<Overview | null>(null);
const loadError = ref("");
const now = ref(Date.now());

async function load(run: PollRun) {
  try {
    data.value = await overviewApi.get({ background: run.background });
    now.value = Date.now();
    loadError.value = "";
  } catch (err) {
    loadError.value = t(errorKey(err));
  }
}
const { refresh } = usePolling(load, OVERVIEW_POLL_MS);

const when = (value: string | null | undefined) => formatDateTime(value, locale.value);
const ago = (value: string | null | undefined) => formatRelative(value, now.value, locale.value);
const num = (value: number) => formatNumber(value, locale.value);

const round = computed(() => data.value?.last_round ?? null);
const roundEnd = computed(() => {
  const r = round.value;
  if (!r) return "";
  return r.finished_at ?? r.planned_at;
});

const severities = computed(() =>
  SEVERITIES.flatMap((sev) => {
    const n = data.value?.alerts.open_by_severity[sev] ?? 0;
    return n > 0 ? [{ sev, n }] : [];
  }),
);

const maintenanceRows = computed(() => {
  const m = data.value?.maintenance;
  if (!m) return [];
  return [
    { key: "toVerify", n: m.to_verify },
    { key: "notChecked", n: m.not_checked_14d },
    { key: "pruneFailed", n: m.prune_failed },
    { key: "unknownCopies", n: m.unknown_copies },
  ] as const;
});
const openMigrations = computed(() => {
  const m = data.value?.migrations;
  return Boolean(m && m.pending.length + m.running.length + m.attention.length > 0);
});
const maintenanceFine = computed(() => maintenanceRows.value.every((r) => r.n === 0));

function spaceText(d: OverviewDestination): string {
  if (d.used_bytes === null && d.free_bytes === null) return t("overview.destinations.notReported");
  const used = d.used_bytes === null ? t("overview.destinations.unknownValue") : formatBytes(d.used_bytes, locale.value);
  if (d.free_bytes === null) return t("overview.destinations.usedOnly", { used });
  return t("overview.destinations.usedFree", { used, free: formatBytes(d.free_bytes, locale.value) });
}
</script>

<template>
  <div class="space-y-6" data-testid="overview-view">
    <div class="flex flex-wrap items-start justify-between gap-3">
      <div>
        <h1 class="flex items-center gap-2 text-2xl font-semibold">
          <LayoutDashboard class="size-6 text-muted-foreground" aria-hidden="true" />
          {{ t("overview.title") }}
        </h1>
        <p class="mt-1 max-w-3xl text-sm text-muted-foreground">{{ t("overview.intro") }}</p>
      </div>
      <p v-if="data" class="text-xs text-muted-foreground" data-testid="overview-updated">
        {{ t("overview.updated", { at: when(data.generated_at) }) }}
      </p>
    </div>

    <UiAlert v-if="loadError" variant="error" data-testid="overview-error">
      <p>{{ loadError }}</p>
      <UiButton class="mt-3" variant="secondary" size="sm" @click="refresh">{{ t("common.retry") }}</UiButton>
    </UiAlert>

    <p v-if="data === null && !loadError" role="status" class="text-sm text-muted-foreground">{{ t("common.loading") }}</p>

    <template v-if="data">
      <div class="grid grid-cols-1 gap-4 md:grid-cols-2 xl:grid-cols-3">
        <!-- Last round -->
        <OverviewCard id="round" :title="t('overview.round.title')" :icon="CalendarClock">
          <template v-if="round">
            <p class="flex flex-wrap items-center gap-2">
              <span v-if="round.schedule_deleted" class="font-medium" data-testid="overview-round-name">{{ round.name }}</span>
              <span v-if="round.schedule_deleted" class="text-xs text-muted-foreground" data-testid="overview-round-deleted">{{
                t("overview.round.deleted")
              }}</span>
              <RouterLink
                v-else
                :to="{ name: 'schedule', params: { id: round.schedule_id } }"
                class="font-medium text-primary hover:underline"
                data-testid="overview-round-name"
                >{{ round.name }}</RouterLink
              >
              <UiBadge :tone="runLook(round.status).tone" :icon="runLook(round.status).icon" data-testid="overview-round-status">
                {{ t(`schedules.status.${round.status}`) }}
              </UiBadge>
            </p>
            <p v-if="round.status === 'skipped'" class="text-muted-foreground">
              {{ t("overview.round.plannedAt", { at: when(round.planned_at) }) }}
              <span v-if="round.reason" class="block">{{ reasonText(t, round.reason) }}</span>
            </p>
            <template v-else>
              <p class="text-muted-foreground">{{ t("overview.round.endedAt", { at: when(roundEnd) }) }}</p>
              <p data-testid="overview-round-counts">
                {{
                  t("overview.round.counts", {
                    succeeded: num(round.succeeded),
                    failed: num(round.failed + round.unknown),
                    skipped: num(round.skipped + round.cancelled),
                  })
                }}
              </p>
            </template>
          </template>
          <p v-else class="text-muted-foreground" data-testid="overview-round-none">{{ t("overview.round.none") }}</p>
          <template #footer>
            <RouterLink
              v-if="round"
              :to="{ name: 'schedule-run', params: { id: round.id } }"
              class="text-primary hover:underline"
              data-testid="overview-round-link"
              >{{ t("overview.round.open") }}</RouterLink
            >
            <RouterLink v-else :to="{ name: 'schedules' }" class="text-primary hover:underline">{{ t("overview.round.toRounds") }}</RouterLink>
          </template>
        </OverviewCard>

        <!-- Unreachable nodes -->
        <OverviewCard id="nodes" :title="t('overview.nodes.title')" :icon="Server">
          <p v-if="data.nodes_total === 0" class="text-muted-foreground">{{ t("overview.nodes.none") }}</p>
          <AllFine v-else-if="data.nodes_unreachable.length === 0">{{ t("overview.nodes.allReachable") }}</AllFine>
          <ul v-else class="space-y-1.5" data-testid="overview-nodes-list">
            <li v-for="n in data.nodes_unreachable" :key="n.id" class="flex items-start gap-2">
              <ServerOff class="mt-0.5 size-4 shrink-0 text-danger-ink" aria-hidden="true" />
              <span class="min-w-0">
                <span class="font-medium break-words">{{ n.name }}</span>
                <span class="block text-xs text-muted-foreground" :title="when(n.since)">
                  {{ n.since ? t("overview.nodes.since", { ago: ago(n.since) }) : t("overview.nodes.never") }}
                </span>
              </span>
            </li>
          </ul>
          <template #footer>
            <RouterLink :to="{ name: 'nodes' }" class="text-primary hover:underline">{{ t("overview.nodes.open") }}</RouterLink>
          </template>
        </OverviewCard>

        <!-- Migrations (phase 2): only while at least one is open -->
        <OverviewCard v-if="openMigrations" id="migrations" :title="t('overview.migrations.title')" :icon="ArrowRightLeft">
          <PendingMigrations :migrations="data.migrations!" :now="now" />
          <template #footer>
            <RouterLink :to="{ name: 'migrations' }" class="text-primary hover:underline">{{ t("overview.migrations.all") }}</RouterLink>
          </template>
        </OverviewCard>

        <!-- Open alerts -->
        <OverviewCard id="alerts" :title="t('overview.alerts.title')" :icon="Bell">
          <AllFine v-if="data.alerts.open === 0">{{ t("overview.alerts.none") }}</AllFine>
          <template v-else>
            <p class="font-medium" data-testid="overview-alerts-total">{{ t("overview.alerts.open", { n: data.alerts.open }) }}</p>
            <ul class="flex flex-wrap gap-2">
              <li v-for="s in severities" :key="s.sev">
                <UiBadge :tone="SEVERITY_TONE[s.sev]" :icon="CircleAlert" :data-testid="`overview-severity-${s.sev}`">
                  {{ t(`alerts.severities.${s.sev}`) }}: {{ num(s.n) }}
                </UiBadge>
              </li>
            </ul>
          </template>
          <template #footer>
            <RouterLink :to="{ name: 'alerts' }" class="text-primary hover:underline">{{ t("overview.alerts.openPage") }}</RouterLink>
          </template>
        </OverviewCard>

        <!-- Destinations -->
        <OverviewCard id="destinations" :title="t('overview.destinations.title')" :icon="HardDrive">
          <p v-if="data.destinations.length === 0" class="text-muted-foreground">{{ t("overview.destinations.none") }}</p>
          <ul v-else class="space-y-1.5" data-testid="overview-destinations-list">
            <li v-for="d in data.destinations" :key="d.id" class="flex flex-wrap items-baseline justify-between gap-x-3">
              <span class="font-medium break-words">
                {{ d.name }}
                <UiBadge v-if="!d.enabled" class="ml-1">{{ t("overview.destinations.disabled") }}</UiBadge>
              </span>
              <span class="text-muted-foreground" :title="d.space_at ? when(d.space_at) : undefined" :data-testid="`overview-space-${d.id}`">
                {{ spaceText(d) }}
              </span>
            </li>
          </ul>
          <template #footer>
            <RouterLink :to="{ name: 'destinations' }" class="text-primary hover:underline">{{ t("overview.destinations.open") }}</RouterLink>
          </template>
        </OverviewCard>

        <!-- Maintenance -->
        <OverviewCard id="maintenance" :title="t('overview.maintenance.title')" :icon="Wrench">
          <AllFine v-if="maintenanceFine">{{ t("overview.maintenance.fine") }}</AllFine>
          <ul v-else class="space-y-1.5">
            <li v-for="r in maintenanceRows.filter((x) => x.n > 0)" :key="r.key" class="flex items-start gap-2" :data-testid="`overview-maintenance-${r.key}`">
              <CircleHelp class="mt-0.5 size-4 shrink-0 text-warning-ink" aria-hidden="true" />
              <span>{{ t(`overview.maintenance.${r.key}`, { n: r.n }) }}</span>
            </li>
          </ul>
          <template #footer>
            <RouterLink :to="{ name: 'destinations' }" class="text-primary hover:underline">{{ t("overview.maintenance.open") }}</RouterLink>
          </template>
        </OverviewCard>
      </div>

      <!-- Stacks without a recent copy -->
      <OverviewCard id="stacks" :title="t('overview.stacks.title')" :icon="Layers">
        <p v-if="data.stacks_total === 0" class="text-muted-foreground">{{ t("overview.stacks.none") }}</p>
        <AllFine v-else-if="data.stacks_without_recent_copy.length === 0">{{ t("overview.stacks.allRecent") }}</AllFine>
        <ul v-else class="divide-y divide-border" data-testid="overview-stacks-list">
          <li v-for="s in data.stacks_without_recent_copy" :key="s.id" class="flex flex-wrap items-baseline justify-between gap-x-4 gap-y-0.5 py-1.5">
            <span class="min-w-0">
              <RouterLink :to="{ name: 'stack', params: { id: s.id } }" class="font-medium text-primary break-words hover:underline">{{ s.name }}</RouterLink>
              <span class="ml-2 text-xs text-muted-foreground">{{ t("overview.stacks.onNode", { node: s.node }) }}</span>
            </span>
            <span class="flex items-center gap-1.5 text-muted-foreground">
              <CircleAlert class="size-4 shrink-0 text-warning-ink" aria-hidden="true" />
              {{ s.last_complete_copy_at ? t("overview.stacks.lastCopy", { at: when(s.last_complete_copy_at) }) : t("overview.stacks.noCopy") }}
            </span>
          </li>
        </ul>
        <details v-if="data.stacks_unscheduled.length" class="rounded-lg border border-border px-3 py-2" data-testid="overview-unscheduled">
          <summary class="cursor-pointer font-medium">
            {{ t("overview.stacks.unscheduled", { n: data.stacks_unscheduled.length }) }}
          </summary>
          <p class="mt-1 text-muted-foreground">{{ t("overview.stacks.unscheduledHelp") }}</p>
          <ul class="mt-2 space-y-1">
            <li v-for="s in data.stacks_unscheduled" :key="s.id" class="flex flex-wrap items-baseline justify-between gap-x-4">
              <span class="min-w-0">
                <RouterLink :to="{ name: 'stack', params: { id: s.id } }" class="text-primary break-words hover:underline">{{ s.name }}</RouterLink>
                <span class="ml-2 text-xs text-muted-foreground">{{ t("overview.stacks.onNode", { node: s.node }) }}</span>
              </span>
              <span class="text-muted-foreground">
                {{ s.last_complete_copy_at ? t("overview.stacks.lastCopy", { at: when(s.last_complete_copy_at) }) : t("overview.stacks.noCopy") }}
              </span>
            </li>
          </ul>
        </details>
        <template #footer>
          <RouterLink :to="{ name: 'schedules' }" class="text-primary hover:underline">{{ t("overview.stacks.open") }}</RouterLink>
        </template>
      </OverviewCard>
    </template>
  </div>
</template>
