<script setup lang="ts">
import { Settings2 } from "@lucide/vue";
import { ref, watch } from "vue";
import { useI18n } from "vue-i18n";
import { type ScheduleSettings, schedulesApi } from "@/api/schedules";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiButton from "@/components/ui/UiButton.vue";
import UiInput from "@/components/ui/UiInput.vue";
import { scheduleErrorKey } from "@/lib/schedules";

/** Round settings: nodes working together in a run, longest queue wait for a busy node. */
const props = defineProps<{ settings: ScheduleSettings; admin: boolean }>();
const emit = defineEmits<{ saved: [settings: ScheduleSettings] }>();
const { t } = useI18n();

const nodes = ref("");
const wait = ref("");
const saving = ref(false);
const message = ref<{ ok: boolean; text: string } | null>(null);

watch(
  () => props.settings,
  (s) => {
    nodes.value = String(s.max_parallel_nodes);
    wait.value = String(s.queue_wait_minutes);
  },
  { immediate: true },
);

function valid(value: string, min: number, max: number): number | null {
  if (!/^\d{1,4}$/.test(value.trim())) return null;
  const n = Number(value);
  return n >= min && n <= max ? n : null;
}

async function save() {
  message.value = null;
  const n = valid(nodes.value, 1, 16);
  const w = valid(wait.value, 5, 720);
  if (n === null || w === null) {
    message.value = { ok: false, text: t("schedules.settings.invalid") };
    return;
  }
  saving.value = true;
  try {
    const saved = await schedulesApi.saveSettings({ max_parallel_nodes: n, queue_wait_minutes: w });
    emit("saved", saved);
    message.value = { ok: true, text: t("schedules.settings.saved") };
  } catch (err) {
    message.value = { ok: false, text: t(scheduleErrorKey(err)) };
  } finally {
    saving.value = false;
  }
}
</script>

<template>
  <section
    class="space-y-4 rounded-xl border border-zinc-200 bg-white p-5 dark:border-zinc-800 dark:bg-zinc-900"
    aria-labelledby="schedule-settings-title"
    data-testid="schedule-settings"
  >
    <h2 id="schedule-settings-title" class="flex items-center gap-2 text-lg font-semibold">
      <Settings2 class="size-5 text-zinc-500" aria-hidden="true" />
      {{ t("schedules.settings.title") }}
    </h2>
    <form class="grid gap-4 sm:grid-cols-2" @submit.prevent="save">
      <UiInput
        v-model="nodes"
        :label="t('schedules.settings.maxParallel')"
        :hint="t('schedules.settings.maxParallelHint')"
        inputmode="numeric"
        :disabled="!admin"
        data-testid="settings-nodes"
      />
      <UiInput
        v-model="wait"
        :label="t('schedules.settings.queueWait')"
        :hint="t('schedules.settings.queueWaitHint')"
        inputmode="numeric"
        :disabled="!admin"
        data-testid="settings-wait"
      />
      <div v-if="admin" class="sm:col-span-2">
        <UiButton type="submit" variant="secondary" :loading="saving" data-testid="settings-save">{{ t("schedules.settings.save") }}</UiButton>
      </div>
    </form>
    <p class="text-sm text-zinc-600 dark:text-zinc-400">{{ t("schedules.settings.zoneNote", { zone: settings.installation_time_zone }) }}</p>
    <UiAlert v-if="message" :variant="message.ok ? 'success' : 'error'" data-testid="settings-message">{{ message.text }}</UiAlert>
  </section>
</template>
