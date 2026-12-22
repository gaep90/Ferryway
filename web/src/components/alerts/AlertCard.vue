<script setup lang="ts">
import { CheckCheck, CircleX, Dot, X } from "@lucide/vue";
import { computed } from "vue";
import { useI18n } from "vue-i18n";
import { RouterLink } from "vue-router";
import type { AlertDetail, AlertItem } from "@/api/alerts";
import UiButton from "@/components/ui/UiButton.vue";
import { useLocale } from "@/i18n";
import { deliveryErrorKey, reasonKey, titleKey, titleParams } from "@/lib/alerts";
import { formatDateTime } from "@/lib/format";
import SeverityBadge from "./SeverityBadge.vue";

const props = defineProps<{
  alert: AlertItem | AlertDetail;
  admin: boolean;
  highlighted?: boolean;
  busy?: boolean;
}>();
const emit = defineEmits<{ read: [id: string]; close: [id: string] }>();
const { t, te } = useI18n();
const { locale } = useLocale();

const when = (iso: string | null) => formatDateTime(iso, locale.value);
const resolved = computed(() => props.alert.status === "closed" && props.alert.kind === "lasting" && props.alert.closed_by === "system");
const title = computed(() => {
  const params = titleParams(props.alert, (iso) => when(iso));
  return t(titleKey(props.alert, resolved.value, (key) => te(key)), params);
});
/** What happened (failure code of a backup, a catalog copy or an integrity check), in the
 * user's language. */
const reason = computed(() => {
  const found = reasonKey(props.alert.event, props.alert.params.reason, (key) => te(key), props.alert.params.variant);
  return found ? t(found.key, { ...titleParams(props.alert, (iso) => when(iso)), code: found.code }) : "";
});
/** An alert of a migration leads to its page; the one about a stack that did not start again
 * and the reminder to confirm carry no migration id: they lead to the stack, whose banner opens
 * the migration. */
const migrationLink = computed(() => {
  const { migration_id: id, variant } = props.alert.params;
  if (typeof id === "string" && id) return { name: "migration", params: { id } };
  if ((variant === "migration" || props.alert.event === "migration_waiting") && props.alert.stack_id) return { name: "stack", params: { id: props.alert.stack_id } };
  return null;
});
const closedText = computed(() =>
  props.alert.closed_by === "user"
    ? t("alerts.list.closedByUser")
    : props.alert.closed_by === "gone"
      ? t("alerts.list.closedGone")
      : t("alerts.list.closedBySystem"),
);
function deliveryKind(kind: string): string {
  // A closing message says "resolved" only when the problem ended.
  if (kind === "resolved" && props.alert.closed_by !== "system") return t("alerts.list.deliveryKind.closed");
  return t(`alerts.list.deliveryKind.${kind}`);
}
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
      'rounded-xl border bg-card p-4',
      highlighted ? 'border-primary ring-2 ring-ring' : 'border-border',
    ]"
    :data-testid="`alert-${alert.id}`"
  >
    <div class="flex flex-wrap items-start justify-between gap-3">
      <div class="min-w-0 space-y-1.5">
        <div class="flex flex-wrap items-center gap-2">
          <SeverityBadge :severity="alert.severity" />
          <span v-if="alert.unread" class="inline-flex items-center text-xs font-semibold text-primary" data-testid="unread">
            <Dot class="size-5" aria-hidden="true" />{{ t("alerts.list.unread") }}
          </span>
          <span v-if="alert.kind === 'one_shot'" class="text-xs text-muted-foreground">{{ t("alerts.list.oneShot") }}</span>
        </div>
        <h3 class="font-medium break-words" data-testid="alert-title">{{ title }}</h3>
        <p class="text-sm text-muted-foreground">
          {{ t("alerts.list.openedAt", { time: when(alert.created_at) }) }}
          <template v-if="alert.occurrences > 1">
            · {{ t("alerts.list.occurrences", { count: alert.occurrences }) }} ·
            {{ t("alerts.list.lastSeen", { time: when(alert.last_seen_at) }) }}
          </template>
          <template v-if="alert.closed_at && alert.kind === 'lasting'">
            · {{ t("alerts.list.closedAt", { time: when(alert.closed_at) }) }}
            ({{ closedText }})
          </template>
        </p>
        <p v-if="reason" class="text-sm break-words" data-testid="alert-reason">{{ reason }}</p>
        <p v-if="migrationLink" class="text-sm">
          <RouterLink :to="migrationLink" class="font-medium text-primary-ink underline underline-offset-2 hover:no-underline" data-testid="alert-migration">
            {{ t("migration.open") }}
          </RouterLink>
        </p>
        <p v-if="alert.operation_id" class="text-xs text-muted-foreground">
          <RouterLink
            :to="{ name: 'operation', params: { id: alert.operation_id } }"
            class="font-medium text-primary-ink underline underline-offset-2 hover:no-underline"
            data-testid="alert-operation"
          >
            {{ t("alerts.list.openOperation") }}
          </RouterLink>
          <span class="ml-1 font-mono">{{ alert.operation_id }}</span>
        </p>
        <p v-if="alert.delivery_failed && !deliveries.length" class="flex items-center gap-1 text-sm text-danger" data-testid="delivery-failed">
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
    <div v-if="deliveries.length" class="mt-3 border-t border-border pt-3">
      <h4 class="text-sm font-medium">{{ t("alerts.list.deliveries") }}</h4>
      <ul class="mt-1 space-y-1 text-sm">
        <li v-for="d in deliveries" :key="`${d.channel_id}-${d.kind}-${d.created_at}`" :data-testid="`delivery-${d.status}`">
          {{ d.channel_name }} · {{ deliveryKind(d.kind) }} ·
          <strong :class="d.status === 'failed' ? 'text-danger' : ''">{{ t(`alerts.list.delivery.${d.status}`) }}</strong>
          <span v-if="d.status !== 'sent' && d.last_error"> · {{ deliveryError(d.last_error) }}</span>
        </li>
      </ul>
    </div>
  </article>
</template>
