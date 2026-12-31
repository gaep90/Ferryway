<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { useI18n } from "vue-i18n";
import { activityApi } from "@/api/endpoints";
import type { ActivityDetail } from "@/api/types";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiBadge from "@/components/ui/UiBadge.vue";
import { useLocale } from "@/i18n";
import { isActive, operationReasonKey, OPERATION_POLL_MS, shortDuration, stateLook, STEP_NAMES, stepNameKey } from "@/lib/activity";
import { formatBytes } from "@/lib/format";
import { type PollRun, usePolling } from "@/lib/polling";

/** A backup followed on the stack's page: its steps, how far it is, how it ended. */
const props = defineProps<{ operationId: string }>();
const emit = defineEmits<{ finished: [] }>();
const { t, te } = useI18n();
const { locale } = useLocale();

const op = ref<ActivityDetail | null>(null);
const failed = ref(false);
/** The central's own last steps may still run after the node's result. */
const over = computed(() => !!op.value && !isActive(op.value.state) && !op.value.steps.some((s) => s.state === "running"));

async function load(run: PollRun = { background: false }) {
  if (over.value && op.value?.id === props.operationId) return;
  try {
    op.value = await activityApi.get(props.operationId, { background: run.background });
    failed.value = false;
    if (over.value) emit("finished");
  } catch {
    failed.value = true;
  }
}
const { refresh } = usePolling(load, OPERATION_POLL_MS);
watch(
  () => props.operationId,
  () => {
    op.value = null;
    void refresh();
  },
);

const steps = computed(() => {
  const order = STEP_NAMES as readonly string[];
  return [...(op.value?.steps ?? [])].sort((a, b) => order.indexOf(a.name) - order.indexOf(b.name));
});
function stepLabel(name: string): string {
  const key = stepNameKey(op.value?.type, name, te);
  return key ? t(key) : name;
}
const progress = computed(() => (op.value?.state === "running" ? op.value.progress : null));
const percent = computed(() => {
  const p = progress.value;
  if (!p) return null;
  if (p.percent >= 0) return Math.min(100, p.percent);
  return p.total_bytes > 0 ? Math.min(100, Math.round((p.bytes_done / p.total_bytes) * 100)) : null;
});
const reason = computed(() => {
  const code = op.value?.failure_reason;
  if (!code) return "";
  const key = operationReasonKey(op.value?.type, code, te);
  return key ? t(key) : code;
});
const outcome = computed(() => {
  if (!op.value || !over.value) return null;
  if (op.value.state === "succeeded") {
    const ms = op.value.downtime_ms;
    return {
      variant: "success" as const,
      text: ms === null ? t("backup.follow.done") : t("backup.follow.doneDowntime", { time: shortDuration(ms / 1000) }),
    };
  }
  return { variant: "error" as const, text: reason.value || t(`activity.states.${op.value.state}`) };
});
</script>

<template>
  <div class="space-y-3 rounded-lg border border-border p-4" data-testid="backup-follow" aria-live="polite">
    <p v-if="!op" class="text-sm text-muted-foreground">{{ failed ? t("backup.follow.unavailable") : t("common.loading") }}</p>
    <template v-else>
      <p class="flex flex-wrap items-center gap-2 text-sm font-medium">
        {{ t("backup.follow.title") }}
        <UiBadge :tone="stateLook(op.state).tone" :icon="stateLook(op.state).icon" data-testid="backup-follow-state">{{
          t(`activity.states.${op.state}`)
        }}</UiBadge>
      </p>
      <p v-if="op.state === 'waiting'" class="text-sm text-muted-foreground" data-testid="backup-follow-queued">{{ t("backup.now.queued") }}</p>
      <ol class="flex flex-wrap gap-x-4 gap-y-1.5 text-sm" data-testid="backup-follow-steps">
        <li v-for="s in steps" :key="s.name" class="flex items-center gap-1.5" :class="s.state === 'pending' ? 'text-muted-foreground' : ''">
          <component :is="stateLook(s.state).icon" class="size-4" :class="s.state === 'running' ? 'animate-spin motion-reduce:animate-none' : ''" aria-hidden="true" />
          {{ stepLabel(s.name) }}
          <span class="sr-only">{{ t(`activity.steps.states.${s.state}`) }}</span>
        </li>
      </ol>
      <div v-if="progress" class="space-y-1">
        <div
          v-if="percent !== null"
          role="progressbar"
          :aria-valuenow="percent"
          aria-valuemin="0"
          aria-valuemax="100"
          :aria-label="t('activity.progress.title')"
          class="h-2 overflow-hidden rounded-full bg-muted"
        >
          <div class="h-full bg-primary" :style="{ width: `${percent}%` }" />
        </div>
        <p class="text-xs text-muted-foreground">
          {{
            progress.total_bytes > 0
              ? t("activity.progress.read", { done: formatBytes(progress.bytes_done, locale), total: formatBytes(progress.total_bytes, locale) })
              : t("activity.progress.readNoTotal", { done: formatBytes(progress.bytes_done, locale) })
          }}
        </p>
      </div>
      <UiAlert v-if="outcome" :variant="outcome.variant" data-testid="backup-follow-outcome">{{ outcome.text }}</UiAlert>
      <RouterLink :to="{ name: 'operation', params: { id: op.id } }" class="inline-block text-sm text-primary hover:underline" data-testid="backup-started-link">{{
        t("backup.follow.details")
      }}</RouterLink>
    </template>
  </div>
</template>
