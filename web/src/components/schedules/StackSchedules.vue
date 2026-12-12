<script setup lang="ts">
import { CalendarClock } from "@lucide/vue";
import { ref, watch } from "vue";
import { useI18n } from "vue-i18n";
import { type StackSchedule, schedulesApi } from "@/api/schedules";
import UiBadge from "@/components/ui/UiBadge.vue";
import { useLocale } from "@/i18n";
import { daysText, formatInZone, scheduleErrorKey } from "@/lib/schedules";

/** "Rounds" section of the stack page: the rounds holding the stack and their next run. */
const props = defineProps<{ stackId: string }>();
const { t } = useI18n();
const { locale } = useLocale();

const rounds = ref<StackSchedule[] | null>(null);
const error = ref("");

async function load() {
  try {
    rounds.value = await schedulesApi.ofStack(props.stackId);
    error.value = "";
  } catch (err) {
    error.value = t(scheduleErrorKey(err));
  }
}
watch(() => props.stackId, load, { immediate: true });
</script>

<template>
  <section class="space-y-2" aria-labelledby="stack-schedules-title" data-testid="stack-schedules">
    <h3 id="stack-schedules-title" class="flex items-center gap-2 text-lg font-semibold">
      <CalendarClock class="size-5 text-zinc-500" aria-hidden="true" />
      {{ t("schedules.stack.title") }}
    </h3>
    <p v-if="error" class="text-sm text-red-700 dark:text-red-300" role="alert">{{ error }}</p>
    <p v-else-if="rounds === null" role="status" class="text-sm text-zinc-600 dark:text-zinc-400">{{ t("common.loading") }}</p>
    <p v-else-if="rounds.length === 0" class="text-sm text-zinc-600 dark:text-zinc-400" data-testid="stack-schedules-empty">
      {{ t("schedules.stack.empty") }}
    </p>
    <ul v-else class="space-y-1 text-sm">
      <li v-for="r in rounds" :key="r.id" class="flex flex-wrap items-center gap-2" :data-testid="`stack-schedule-${r.id}`">
        <RouterLink :to="{ name: 'schedule', params: { id: r.id } }" class="font-medium text-teal-800 hover:underline dark:text-teal-300">
          {{ r.name }}
        </RouterLink>
        <span class="text-zinc-600 dark:text-zinc-400">
          {{ t("schedules.when", { time: r.time, days: daysText(t, r.weekdays, locale), zone: r.time_zone }) }},
          {{ t("schedules.stack.position", { n: r.position + 1 }) }}
        </span>
        <UiBadge v-if="!r.enabled">{{ t("schedules.stack.disabled") }}</UiBadge>
        <span v-else-if="r.next_run_at">{{ t("schedules.stack.next", { at: formatInZone(r.next_run_at, r.time_zone, locale) }) }}</span>
      </li>
    </ul>
  </section>
</template>
