<script setup lang="ts">
// The buttons of a migration's page: each only when the central's `can` flag is true (the start
// on the old node also shows disabled, with its reason). The one that stops or deletes something
// comes last, full width on a phone.
import { computed } from "vue";
import { useI18n } from "vue-i18n";
import UiButton from "@/components/ui/UiButton.vue";
import type { MigrationCan, MigrationDetail, Readiness } from "@/lib/migrations";

export type DialogName = "precopy" | "switch" | "cancel" | "confirm" | "return" | "close" | "returnLost" | "startNew" | "startOrigin" | "startOriginLost" | "removePrepared" | "closeChild";
export type DirectAction = "check" | "retry" | "retryCleanup" | "arrivalStop";

const props = defineProps<{ migration: MigrationDetail; can: MigrationCan; ready: Readiness | null; names: { from: string; to: string } }>();
const emit = defineEmits<{ open: [name: DialogName]; run: [action: DirectAction] }>();
const { t } = useI18n();

const m = computed(() => props.migration);
/** Images and bind folders are listed as prepared but never removed: with nothing else left the
 * button would do nothing. */
const removable = computed(() => {
  const p = m.value.prepared;
  return Boolean(props.can.remove_prepared && p && (p.containers.length || p.volumes.length || p.networks.length || p.portainer_stack));
});
const blocked = computed(() => !props.ready?.ok);
</script>

<template>
  <div class="space-y-3" data-testid="migration-actions">
    <p v-if="m.state === 'rollback_failed' && !can.start_origin && !can.start_origin_lost" id="start-origin-reason" class="text-sm text-warning-ink" data-testid="migration-wait-arrival">
      {{ t("migration.rollback.waitArrival", { to: names.to }) }}
    </p>
    <!-- What blocks is listed at the top of the page ("What to do now"), which describes the button. -->
    <p v-if="blocked && (can.precopy || can.switch)" class="text-sm text-muted-foreground" data-testid="migration-blocked">
      {{ t("migration.blocked", { action: can.switch ? t("migration.switch.start", names) : t("migration.precopy.start") }) }}
    </p>
    <div class="flex flex-col gap-2 sm:flex-row sm:flex-wrap">
      <UiButton v-if="can.start_new" data-testid="migration-start-new" @click="emit('open', 'startNew')">{{ t("migration.back.startNew", names) }}</UiButton>
      <UiButton v-if="can.confirm" data-testid="migration-confirm" @click="emit('open', 'confirm')">{{ t("migration.confirm.action", names) }}</UiButton>
      <UiButton v-if="can.return" variant="secondary" data-testid="migration-return" @click="emit('open', 'return')">{{ t("migration.back.action", names) }}</UiButton>
      <UiButton v-if="can.retry_cleanup" data-testid="migration-retry-cleanup" @click="emit('run', 'retryCleanup')">{{ t("migration.retryCleanup") }}</UiButton>
      <UiButton v-if="can.retry" :variant="m.state === 'returned' ? 'secondary' : 'primary'" data-testid="migration-retry" @click="emit('run', 'retry')">{{ t("migration.retry", names) }}</UiButton>
      <RouterLink
        v-if="can.retry"
        :to="{ name: 'migration-target', params: { id: m.stack_id } }"
        class="inline-flex items-center justify-center rounded-lg border border-input bg-card px-4 py-2 text-sm font-medium hover:bg-accent"
        data-testid="migration-other-node"
      >
        {{ t("migration.otherNode") }}
      </RouterLink>
      <UiButton v-if="can.check" variant="secondary" data-testid="migration-check-again" @click="emit('run', 'check')">{{ t("migration.checkAgain") }}</UiButton>
      <UiButton
        v-if="can.precopy"
        :variant="can.switch ? 'secondary' : 'primary'"
        :disabled="blocked"
        :aria-describedby="blocked ? 'migration-next' : undefined"
        data-testid="migration-precopy"
        @click="emit('open', 'precopy')"
      >
        {{ m.precopy ? t("migration.precopy.again") : t("migration.precopy.start") }}
      </UiButton>
      <UiButton v-if="can.cancel" variant="secondary" data-testid="migration-cancel" @click="emit('open', 'cancel')">
        {{ m.state === "switching" ? t("migration.cancelSwitch") : t("migration.cancel") }}
      </UiButton>
      <UiButton v-if="removable" variant="secondary" data-testid="migration-remove-prepared" @click="emit('open', 'removePrepared')">
        {{ m.state === "returned" ? t("migration.back.remove", names) : t("migration.prepared.remove", names) }}
      </UiButton>
      <UiButton v-if="can.close" variant="danger" data-testid="migration-close" @click="emit('open', 'close')">{{ t("migration.close.action") }}</UiButton>
      <UiButton v-if="can.arrival_stop" variant="secondary" data-testid="migration-arrival-stop" @click="emit('run', 'arrivalStop')">
        {{ t("migration.rollback.arrivalStop", names) }}
      </UiButton>
      <UiButton
        v-if="can.start_origin || (m.state === 'rollback_failed' && !can.start_origin_lost)"
        variant="danger"
        :disabled="!can.start_origin"
        :aria-describedby="!can.start_origin ? 'start-origin-reason' : undefined"
        data-testid="migration-start-origin"
        @click="emit('open', 'startOrigin')"
      >
        {{ t("migration.rollback.startOrigin", names) }}
      </UiButton>
      <UiButton v-if="can.return_lost" variant="danger" data-testid="migration-return-lost" @click="emit('open', 'returnLost')">{{ t("migration.lost.action", names) }}</UiButton>
      <UiButton v-if="can.start_origin_lost" variant="danger" data-testid="migration-start-origin-lost" @click="emit('open', 'startOriginLost')">
        {{ t("migration.lost.action", names) }}
      </UiButton>
      <UiButton
        v-if="can.switch"
        variant="danger"
        :disabled="blocked"
        :aria-describedby="blocked ? 'migration-next' : undefined"
        data-testid="migration-switch-start"
        @click="emit('open', 'switch')"
      >
        {{ t("migration.switch.start", names) }}
      </UiButton>
    </div>
  </div>
</template>
