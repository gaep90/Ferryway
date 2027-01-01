<script setup lang="ts">
// Body of the Overview card "Migrations": waiting for the confirmation (with a warning badge
// from day 7), in progress, and needing attention; each line links to its migration.
import { CircleAlert, Clock, LoaderCircle } from "@lucide/vue";
import { computed } from "vue";
import { useI18n } from "vue-i18n";
import type { OverviewMigration } from "@/api/overview";
import UiBadge from "@/components/ui/UiBadge.vue";
import { useLocale } from "@/i18n";
import { formatDateTime, formatRelative } from "@/lib/format";
import { waitingLong } from "@/lib/migrations";

const props = defineProps<{
  migrations: { pending: OverviewMigration[]; running: OverviewMigration[]; attention: OverviewMigration[] };
  now: number;
}>();
const { t } = useI18n();
const { locale } = useLocale();

const groups = computed(() =>
  (
    [
      { key: "pending", icon: Clock, tone: "text-muted-foreground", items: props.migrations.pending },
      { key: "running", icon: LoaderCircle, tone: "text-info-ink", items: props.migrations.running },
      { key: "attention", icon: CircleAlert, tone: "text-danger-ink", items: props.migrations.attention },
    ] as const
  ).filter((g) => g.items.length > 0),
);
const state = (m: OverviewMigration) => t(`migration.states.${m.state}`);
</script>

<template>
  <div class="space-y-3" data-testid="overview-migrations-body">
    <section v-for="g in groups" :key="g.key" :data-testid="`overview-migrations-${g.key}`">
      <h3 class="text-xs font-semibold tracking-wide text-muted-foreground uppercase">{{ t(`overview.migrations.${g.key}`) }}</h3>
      <ul class="mt-1 space-y-1.5">
        <li v-for="m in g.items" :key="m.id" class="flex items-start gap-2">
          <component :is="g.icon" :class="['mt-0.5 size-4 shrink-0', g.tone, g.key === 'running' ? 'animate-spin motion-reduce:animate-none' : '']" aria-hidden="true" />
          <span class="min-w-0">
            <RouterLink :to="{ name: 'migration', params: { id: m.id } }" class="font-medium text-primary break-words hover:underline" :data-testid="`overview-migration-${m.id}`">
              {{ m.stack_name }}
            </RouterLink>
            <span class="ml-2 text-xs text-muted-foreground">{{ t("overview.migrations.route", { from: m.from_node_name ?? "", to: m.to_node_name ?? "" }) }}</span>
            <span class="block text-xs text-muted-foreground">
              <template v-if="g.key === 'running' && m.percent !== null">{{ t("overview.migrations.percent", { state: state(m), percent: m.percent }) }}</template>
              <template v-else>{{ state(m) }}</template>
              <template v-if="m.since">
                ·
                <span :title="formatDateTime(m.since, locale)">{{ t("overview.migrations.since", { relative: formatRelative(m.since, now, locale) }) }}</span>
              </template>
            </span>
            <UiBadge v-if="waitingLong(m)" tone="warning" class="mt-1" :data-testid="`overview-migration-days-${m.id}`">
              {{ t("overview.migrations.days", { days: m.waiting_days ?? 0 }) }}
            </UiBadge>
          </span>
        </li>
      </ul>
    </section>
  </div>
</template>
