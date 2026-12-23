<script setup lang="ts">
import { ArrowLeft, Ban, Play, Server } from "@lucide/vue";
import { computed, ref, watch } from "vue";
import { useI18n } from "vue-i18n";
import { useRoute } from "vue-router";
import { backupApi } from "@/api/endpoints";
import { type RunItem, type ScheduleRunDetail, schedulesApi } from "@/api/schedules";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiBadge from "@/components/ui/UiBadge.vue";
import UiButton from "@/components/ui/UiButton.vue";
import UiDialog from "@/components/ui/UiDialog.vue";
import { useLocale } from "@/i18n";
import { backupErrorKey, shortDuration, stateLook } from "@/lib/activity";
import { type PollRun, usePolling } from "@/lib/polling";
import { formatInZone, reasonText, runLook, SCHEDULES_POLL_MS, scheduleErrorKey } from "@/lib/schedules";
import { useAuthStore } from "@/stores/auth";

/** One run of a round: its nodes (lanes) and its stacks in round order. */
const { t } = useI18n();
const { locale } = useLocale();
const route = useRoute();
const auth = useAuthStore();
const admin = computed(() => auth.isAdmin);
const id = computed(() => String(route.params.id));

const run = ref<ScheduleRunDetail | null>(null);
const loadError = ref("");
const actionError = ref("");
const notice = ref<{ text: string; operation: string | null } | null>(null);

async function load(poll: PollRun = { background: false }) {
  try {
    run.value = await schedulesApi.run(id.value, { background: poll.background });
    loadError.value = "";
  } catch (err) {
    loadError.value = t(scheduleErrorKey(err));
  }
}
const { refresh } = usePolling(load, SCHEDULES_POLL_MS);
watch(id, () => void refresh());

const laneName = computed(() => new Map((run.value?.lanes ?? []).map((l) => [l.id, l.node_name])));
/** A backup that succeeded without a complete copy (some files unreadable, or no copy
 * recorded) does not count as a success: the round counts it as failed (owner decision of
 * 11 Dec), and so does this page. */
function copyFailed(item: RunItem): boolean {
  return item.state === "succeeded" && item.complete !== true;
}
function shownState(item: RunItem): string {
  return copyFailed(item) ? "failed" : item.state;
}
function itemLook(item: RunItem) {
  const state = shownState(item);
  if (state === "queued" || state === "handing_over" || state === "pending") return stateLook("waiting");
  return stateLook(state);
}
function itemReason(item: RunItem): string {
  if (item.reason) return reasonText(t, item.reason);
  if (copyFailed(item)) return t(item.complete === false ? "schedules.run.incompleteReason" : "schedules.run.noCopyReason");
  return "";
}
function retryShown(item: RunItem): boolean {
  return !!item.first_operation_id && item.first_operation_id !== item.operation_id;
}

const cancelOpen = ref(false);
const cancelling = ref(false);
async function cancel() {
  cancelling.value = true;
  actionError.value = "";
  try {
    await schedulesApi.cancelRun(id.value);
    cancelOpen.value = false;
    notice.value = { text: t("schedules.run.cancelRequested"), operation: null };
    await refresh();
  } catch (err) {
    cancelOpen.value = false; // the message is on the page, behind the dialog
    actionError.value = t(scheduleErrorKey(err));
  } finally {
    cancelling.value = false;
  }
}

const starting = ref<string | null>(null);
async function backUpNow(item: RunItem) {
  if (!item.stack_id) return;
  starting.value = item.id;
  actionError.value = "";
  try {
    const answer = await backupApi.start(item.stack_id);
    notice.value = { text: t("schedules.run.backupStarted", { name: item.stack_name }), operation: answer.operation_id };
  } catch (err) {
    actionError.value = t(backupErrorKey(err));
  } finally {
    starting.value = null;
  }
}
</script>

<template>
  <div class="space-y-6" data-testid="schedule-run">
    <RouterLink
      v-if="run"
      :to="{ name: 'schedule', params: { id: run.schedule_id } }"
      class="inline-flex items-center gap-1 text-sm text-primary hover:underline"
    >
      <ArrowLeft class="size-4" aria-hidden="true" />
      {{ run.schedule_name }}
    </RouterLink>

    <UiAlert v-if="loadError" variant="error">
      <p>{{ loadError }}</p>
      <UiButton class="mt-3" variant="secondary" size="sm" @click="refresh">{{ t("common.retry") }}</UiButton>
    </UiAlert>
    <p v-if="!run && !loadError" role="status" class="text-sm text-muted-foreground">{{ t("common.loading") }}</p>

    <template v-if="run">
      <div class="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h1 class="text-2xl font-semibold">{{ t("schedules.run.of", { name: run.schedule_name }) }}</h1>
          <p class="mt-1 flex flex-wrap items-center gap-2 text-sm">
            <UiBadge :tone="runLook(run.status).tone" :icon="runLook(run.status).icon" data-testid="run-status">
              {{ t(`schedules.status.${run.status}`) }}
            </UiBadge>
            <span>{{ t("schedules.run.planned", { at: formatInZone(run.planned_at, run.time_zone, locale) }) }}</span>
            <span v-if="run.duration_s !== null">· {{ shortDuration(run.duration_s) }}</span>
          </p>
          <p v-if="run.reason" class="mt-1 text-sm text-muted-foreground" data-testid="run-reason">{{ reasonText(t, run.reason) }}</p>
        </div>
        <UiButton v-if="admin && run.status === 'running' && !run.cancel_requested_at" variant="danger" data-testid="run-cancel" @click="cancelOpen = true">
          <Ban class="size-4" aria-hidden="true" />
          {{ t("schedules.run.cancel") }}
        </UiButton>
      </div>

      <UiAlert v-if="run.interrupted_at" variant="warning" data-testid="run-interrupted">{{ t("schedules.run.interrupted") }}</UiAlert>
      <UiAlert v-if="actionError" variant="error" data-testid="run-error">{{ actionError }}</UiAlert>
      <UiAlert v-if="notice" variant="info" data-testid="run-notice">
        <p>{{ notice.text }}</p>
        <RouterLink v-if="notice.operation" :to="{ name: 'operation', params: { id: notice.operation } }" class="text-primary underline">
          {{ t("schedules.run.openOperation") }}
        </RouterLink>
      </UiAlert>

      <section v-if="run.lanes.length" aria-labelledby="run-lanes" class="space-y-2">
        <h2 id="run-lanes" class="text-lg font-semibold">{{ t("schedules.run.lanes") }}</h2>
        <ul class="flex flex-wrap gap-2" data-testid="run-lanes-list">
          <li
            v-for="lane in run.lanes"
            :key="lane.id"
            class="flex items-center gap-2 rounded-lg border border-border bg-card px-3 py-1.5 text-sm"
          >
            <Server class="size-4 text-muted-foreground" aria-hidden="true" />
            {{ lane.node_name }}
            <UiBadge :tone="lane.state === 'skipped' ? 'warning' : lane.state === 'done' ? 'success' : 'neutral'">
              {{ t(`schedules.run.laneStates.${lane.state}`) }}
            </UiBadge>
          </li>
        </ul>
      </section>

      <section aria-labelledby="run-items" class="space-y-2">
        <h2 id="run-items" class="text-lg font-semibold">{{ t("schedules.run.items") }}</h2>
        <div class="overflow-x-auto rounded-xl border border-border bg-card">
          <table class="w-full min-w-[52rem] text-left text-sm" data-testid="run-items-table">
            <thead class="border-b border-border text-xs text-muted-foreground uppercase">
              <tr>
                <th scope="col" class="px-4 py-2.5 font-medium">{{ t("schedules.run.columns.stack") }}</th>
                <th scope="col" class="px-4 py-2.5 font-medium">{{ t("schedules.run.columns.state") }}</th>
                <th scope="col" class="px-4 py-2.5 font-medium">{{ t("schedules.run.columns.reason") }}</th>
                <th scope="col" class="px-4 py-2.5 font-medium">{{ t("schedules.run.columns.duration") }}</th>
                <th scope="col" class="px-4 py-2.5 font-medium">{{ t("schedules.run.columns.downtime") }}</th>
                <th scope="col" class="px-4 py-2.5 font-medium">{{ t("schedules.run.columns.actions") }}</th>
              </tr>
            </thead>
            <tbody class="divide-y divide-border">
              <tr v-for="item in run.items" :key="item.id" :data-testid="`run-item-${item.position}`">
                <td class="px-4 py-2.5">
                  <RouterLink v-if="item.stack_id" :to="{ name: 'stack', params: { id: item.stack_id } }" class="font-medium text-primary hover:underline">
                    {{ item.stack_name }}
                  </RouterLink>
                  <span v-else class="font-medium">{{ item.stack_name }}</span>
                  <span v-if="item.lane_id" class="block text-xs text-muted-foreground">{{ laneName.get(item.lane_id) }}</span>
                </td>
                <td class="space-x-1 px-4 py-2.5">
                  <UiBadge :tone="itemLook(item).tone" :icon="itemLook(item).icon" data-testid="item-state">{{ t(`schedules.run.itemStates.${shownState(item)}`) }}</UiBadge>
                  <UiBadge v-if="item.complete === false" tone="warning" data-testid="item-incomplete">{{ t("schedules.run.incomplete") }}</UiBadge>
                  <UiBadge v-else-if="item.state === 'succeeded' && item.complete === null" tone="danger" data-testid="item-no-copy">{{ t("schedules.run.noCopy") }}</UiBadge>
                  <UiBadge v-if="item.late" tone="info" data-testid="item-late">{{ t("schedules.run.late") }}</UiBadge>
                  <span v-if="retryShown(item)" class="block text-xs text-muted-foreground">{{ t("schedules.run.retried") }}</span>
                </td>
                <td class="max-w-md px-4 py-2.5 text-foreground-soft" data-testid="item-reason">{{ itemReason(item) }}</td>
                <td class="px-4 py-2.5 whitespace-nowrap">{{ shortDuration(item.duration_s) || "–" }}</td>
                <td class="px-4 py-2.5 whitespace-nowrap">{{ shortDuration(item.downtime_s) || "–" }}</td>
                <td class="space-y-1 px-4 py-2.5">
                  <RouterLink
                    v-if="item.operation_id"
                    :to="{ name: 'operation', params: { id: item.operation_id } }"
                    class="block text-primary hover:underline"
                    >{{ t("schedules.run.openOperation") }}</RouterLink
                  >
                  <UiButton
                    v-if="admin && item.stack_id && ['failed', 'skipped', 'cancelled', 'unknown'].includes(shownState(item))"
                    size="sm"
                    variant="secondary"
                    :loading="starting === item.id"
                    :data-testid="`item-backup-${item.position}`"
                    @click="backUpNow(item)"
                  >
                    <Play class="size-4" aria-hidden="true" />
                    {{ t("schedules.run.backUpNow") }}
                  </UiButton>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>

      <UiDialog v-model:open="cancelOpen" :title="t('schedules.run.cancelTitle')" :description="t('schedules.run.cancelText')">
        <div class="flex justify-end gap-2">
          <UiButton variant="secondary" @click="cancelOpen = false">{{ t("schedules.editor.cancel") }}</UiButton>
          <UiButton variant="danger" :loading="cancelling" data-testid="run-cancel-confirm" @click="cancel">{{ t("schedules.run.cancel") }}</UiButton>
        </div>
      </UiDialog>
    </template>
  </div>
</template>
