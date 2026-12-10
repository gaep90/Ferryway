<script setup lang="ts">
import { CheckCheck, CircleX, Dot, X } from "@lucide/vue";
import { computed } from "vue";
import { useI18n } from "vue-i18n";
import type { AlertDetail, AlertItem } from "@/api/alerts";
import UiButton from "@/components/ui/UiButton.vue";
import { useLocale } from "@/i18n";
import { deliveryErrorKey, titleParams } from "@/lib/alerts";
import { formatDateTime } from "@/lib/format";
import SeverityBadge from "./SeverityBadge.vue";

const props = defineProps<{
  alert: AlertItem | AlertDetail;
  admin: boolean;
  highlighted?: boolean;
  busy?: boolean;
}>();
const emit = defineEmits<{ read: [id: string]; close: [id: string] }>();
const { t } = useI18n();
const { locale } = useLocale();

const when = (iso: string | null) => formatDateTime(iso, locale.value);
const resolved = computed(() => props.alert.status === "closed" && props.alert.kind === "lasting" && props.alert.closed_by === "system");
const title = computed(() => {
  const params = titleParams(props.alert, (iso) => when(iso));
  return t(`alerts.events.${props.alert.event}.${resolved.value ? "resolved" : "title"}`, params);
});
const deliveries = computed(() => ("deliveries" in props.alert ? props.alert.deliveries : []));
function deliveryError(code: string | null): string {
  const { key, status } = deliveryErrorKey(code);
  return t(key, { status: status ?? "" });
}
</script>

<template>
  <article
    :id="`alert-${alert.id}`"
    :class="[
      'rounded-xl border bg-white p-4 dark:bg-zinc-900',
      highlighted ? 'border-teal-500 ring-2 ring-teal-300 dark:ring-teal-700' : 'border-zinc-200 dark:border-zinc-800',
    ]"
    :data-testid="`alert-${alert.id}`"
  >
    <div class="flex flex-wrap items-start justify-between gap-3">
      <div class="min-w-0 space-y-1.5">
        <div class="flex flex-wrap items-center gap-2">
          <SeverityBadge :severity="alert.severity" />
          <span v-if="alert.unread" class="inline-flex items-center text-xs font-semibold text-teal-800 dark:text-teal-300" data-testid="unread">
            <Dot class="size-5" aria-hidden="true" />{{ t("alerts.list.unread") }}
          </span>
          <span v-if="alert.kind === 'one_shot'" class="text-xs text-zinc-600 dark:text-zinc-400">{{ t("alerts.list.oneShot") }}</span>
        </div>
        <h3 class="font-medium break-words" data-testid="alert-title">{{ title }}</h3>
        <p class="text-sm text-zinc-600 dark:text-zinc-400">
          {{ t("alerts.list.openedAt", { time: when(alert.created_at) }) }}
          <template v-if="alert.occurrences > 1">
            · {{ t("alerts.list.occurrences", { count: alert.occurrences }) }} ·
            {{ t("alerts.list.lastSeen", { time: when(alert.last_seen_at) }) }}
          </template>
          <template v-if="alert.closed_at && alert.kind === 'lasting'">
            · {{ t("alerts.list.closedAt", { time: when(alert.closed_at) }) }}
            ({{ alert.closed_by === "user" ? t("alerts.list.closedByUser") : t("alerts.list.closedBySystem") }})
          </template>
        </p>
        <p v-if="alert.operation_id" class="font-mono text-xs text-zinc-600 dark:text-zinc-400">
          {{ t("alerts.list.operation", { id: alert.operation_id }) }}
        </p>
        <p v-if="alert.delivery_failed && !deliveries.length" class="flex items-center gap-1 text-sm text-red-800 dark:text-red-300" data-testid="delivery-failed">
          <CircleX class="size-4" aria-hidden="true" />
          {{ t("alerts.list.delivery.failed") }}
        </p>
      </div>
      <div class="flex flex-wrap gap-2">
        <UiButton v-if="alert.unread" size="sm" variant="secondary" :disabled="busy" data-testid="mark-read" @click="emit('read', alert.id)">
          <CheckCheck class="size-4" aria-hidden="true" />
          {{ t("alerts.list.markRead") }}
        </UiButton>
        <UiButton
          v-if="admin && alert.status === 'open' && alert.kind === 'lasting'"
          size="sm"
          variant="ghost"
          :disabled="busy"
          :title="t('alerts.list.closeHint')"
          data-testid="close-alert"
          @click="emit('close', alert.id)"
        >
          <X class="size-4" aria-hidden="true" />
          {{ t("alerts.list.close") }}
        </UiButton>
      </div>
    </div>
    <div v-if="deliveries.length" class="mt-3 border-t border-zinc-200 pt-3 dark:border-zinc-800">
      <h4 class="text-sm font-medium">{{ t("alerts.list.deliveries") }}</h4>
      <ul class="mt-1 space-y-1 text-sm">
        <li v-for="d in deliveries" :key="`${d.channel_id}-${d.kind}-${d.created_at}`" :data-testid="`delivery-${d.status}`">
          {{ d.channel_name }} · {{ t(`alerts.list.deliveryKind.${d.kind}`) }} ·
          <strong :class="d.status === 'failed' ? 'text-red-800 dark:text-red-300' : ''">{{ t(`alerts.list.delivery.${d.status}`) }}</strong>
          <span v-if="d.status !== 'sent' && d.last_error"> · {{ deliveryError(d.last_error) }}</span>
        </li>
      </ul>
    </div>
  </article>
</template>
