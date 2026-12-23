<script setup lang="ts">
import { CalendarClock } from "@lucide/vue";
import { ref, watch } from "vue";
import { useI18n } from "vue-i18n";
import { type StackSchedule, schedulesApi } from "@/api/schedules";
import UiBadge from "@/components/ui/UiBadge.vue";
import { useLocale } from "@/i18n";
import { type PollRun, usePolling } from "@/lib/polling";
import { daysText, formatInZone, SCHEDULES_POLL_MS, scheduleErrorKey } from "@/lib/schedules";

/** "Rounds" section of the stack page: the rounds holding the stack and their next run. */
const props = defineProps<{ stackId: string }>();
const { t } = useI18n();
const { locale } = useLocale();

const rounds = ref<StackSchedule[] | null>(null);
const error = ref("");

async function load(run: PollRun = { background: false }) {
  try {
    rounds.value = await schedulesApi.ofStack(props.stackId, { background: run.background });
    error.value = "";
  } catch (err) {
    error.value = t(scheduleErrorKey(err));
  }
}
const { refresh } = usePolling(load, SCHEDULES_POLL_MS);
watch(() => props.stackId, () => void refresh());
</script>

<template>
  <section class="space-y-2" aria-labelledby="stack-schedules-title" data-testid="stack-schedules">
    <h3 id="stack-schedules-title" class="flex items-center gap-2 text-lg font-semibold">
      <CalendarClock class="size-5 text-muted-foreground" aria-hidden="true" />
      {{ t("schedules.stack.title") }}
    </h3>
    <p v-if="error && rounds === null" class="text-sm text-danger" role="alert">{{ error }}</p>
    <p v-else-if="rounds === null" role="status" class="text-sm text-muted-foreground">{{ t("common.loading") }}</p>
    <p v-else-if="rounds.length === 0" class="text-sm text-muted-foreground" data-testid="stack-schedules-empty">
      {{ t("schedules.stack.empty") }}
    </p>
    <ul v-else class="space-y-1 text-sm">
      <li v-for="r in rounds" :key="r.id" class="flex flex-wrap items-center gap-2" :data-testid="`stack-schedule-${r.id}`">
        <RouterLink :to="{ name: 'schedule', params: { id: r.id } }" class="font-medium text-primary hover:underline">
          {{ r.name }}
        </RouterLink>
        <span class="text-muted-foreground">
          {{ t("schedules.when", { time: r.time, days: daysText(t, r.weekdays, locale), zone: r.time_zone }) }},
          {{ t("schedules.stack.position", { n: r.position + 1 }) }}
        </span>
        <UiBadge v-if="!r.enabled">{{ t("schedules.stack.disabled") }}</UiBadge>
        <span v-else-if="r.next_run_at">{{ t("schedules.stack.next", { at: formatInZone(r.next_run_at, r.time_zone, locale) }) }}</span>
      </li>
    </ul>
  </section>
</template>
