<script setup lang="ts">
import { ArrowLeft, CalendarClock, Pencil, Play, Trash2 } from "@lucide/vue";
import { computed, ref, watch } from "vue";
import { useI18n } from "vue-i18n";
import { useRoute, useRouter } from "vue-router";
import { type ScheduleDetail, type ScheduleRun, type ScheduleWarning, schedulesApi } from "@/api/schedules";
import ScheduleEditor from "@/components/schedules/ScheduleEditor.vue";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiBadge from "@/components/ui/UiBadge.vue";
import UiButton from "@/components/ui/UiButton.vue";
import UiDialog from "@/components/ui/UiDialog.vue";
import UiInput from "@/components/ui/UiInput.vue";
import { useLocale } from "@/i18n";
import { shortDuration } from "@/lib/activity";
import { type PollRun, usePolling } from "@/lib/polling";
import { daysText, formatInZone, pingErrorKey, runLook, SCHEDULES_POLL_MS, scheduleErrorKey } from "@/lib/schedules";
import { useAuthStore } from "@/stores/auth";

/** A round: its stacks, next runs, warnings and run history. */
const { t } = useI18n();
const { locale } = useLocale();
const route = useRoute();
const router = useRouter();
const auth = useAuthStore();
const admin = computed(() => auth.isAdmin);
const id = computed(() => String(route.params.id));

const round = ref<ScheduleDetail | null>(null);
const runs = ref<ScheduleRun[] | null>(null);
const installationZone = ref("UTC");
const loadError = ref("");
const actionError = ref("");

async function load(run: PollRun = { background: false }) {
  try {
    const [r, h] = await Promise.all([
      schedulesApi.get(id.value, { background: run.background }),
      schedulesApi.runs(id.value, { background: run.background, limit: 50 }),
    ]);
    round.value = r;
    runs.value = h;
    loadError.value = "";
    if (!run.background && admin.value) {
      installationZone.value = (await schedulesApi.settings().catch(() => null))?.installation_time_zone ?? r.time_zone;
    }
  } catch (err) {
    loadError.value = t(scheduleErrorKey(err));
  }
}
const { refresh } = usePolling(load, SCHEDULES_POLL_MS);
watch(id, () => void refresh());

const whenText = computed(() =>
  round.value
    ? t("schedules.when", { time: round.value.time, days: daysText(t, round.value.weekdays, locale.value), zone: round.value.time_zone })
    : "",
);

function warningText(w: ScheduleWarning): string {
  const values = {
    stack: w.stack_name ?? "",
    other: w.other_schedule_name ?? "",
    node: w.node_name ?? "",
    count: w.count ?? 0,
    cap: w.cap ?? 0,
  };
  const known = ["same_time_overlap", "no_destination", "node_not_connected", "stack_missing", "more_nodes_than_cap"];
  return known.includes(w.code) ? t(`schedules.warnings.${w.code}`, values) : w.code;
}

const leftOut = computed(() => (round.value?.excluded ?? []).filter((e) => e.reason === "chosen").map((e) => e.stack_name));
const waiting = computed(() => (round.value?.excluded ?? []).filter((e) => e.reason === "confirm").map((e) => e.stack_name));

function triggerText(r: ScheduleRun): string {
  if (r.trigger === "scheduled") return t("schedules.trigger.scheduled");
  return r.requested_by_name ? t("schedules.trigger.manualBy", { user: r.requested_by_name }) : t("schedules.trigger.manual");
}
function pingText(r: ScheduleRun): string {
  if (r.ping_status === "failed") {
    const { key, params } = pingErrorKey(r.ping_error);
    return t("schedules.ping.failed", { error: t(key, params) });
  }
  return t(`schedules.ping.${r.ping_status}`);
}
function skippedText(r: ScheduleRun): string {
  const time = formatInZone(r.planned_at, r.time_zone, locale.value, false);
  if (r.reason === "recovery_hold") return t("schedules.detail.skippedHold", { time });
  if (r.reason === "start_failed") return t("schedules.detail.skippedStart", { time });
  return r.reason === "central_stalled" ? t("schedules.detail.skippedStalled", { time }) : t("schedules.detail.skippedOff", { time });
}

const editorOpen = ref(false);
function saved(s: ScheduleDetail) {
  round.value = s;
  void refresh();
}

const starting = ref(false);
const confirmRun = ref(false);
async function runNow() {
  starting.value = true;
  actionError.value = "";
  try {
    const { run_id } = await schedulesApi.runNow(id.value);
    confirmRun.value = false;
    await router.push({ name: "schedule-run", params: { id: run_id } });
  } catch (err) {
    actionError.value = t(scheduleErrorKey(err));
    confirmRun.value = false;
  } finally {
    starting.value = false;
  }
}

const deleteOpen = ref(false);
const deleteName = ref("");
const deleting = ref(false);
async function remove() {
  if (!round.value) return;
  deleting.value = true;
  actionError.value = "";
  try {
    await schedulesApi.remove(round.value.id, deleteName.value);
    deleteOpen.value = false;
    await router.push({ name: "schedules" });
  } catch (err) {
    deleteOpen.value = false; // the message is on the page, behind the dialog
    actionError.value = t(scheduleErrorKey(err));
  } finally {
    deleting.value = false;
  }
}
</script>

<template>
  <div class="space-y-6" data-testid="schedule-detail">
    <RouterLink :to="{ name: 'schedules' }" class="inline-flex items-center gap-1 text-sm text-primary hover:underline">
      <ArrowLeft class="size-4" aria-hidden="true" />
      {{ t("schedules.detail.back") }}
    </RouterLink>

    <UiAlert v-if="loadError" variant="error">
      <p>{{ loadError }}</p>
      <UiButton class="mt-3" variant="secondary" size="sm" @click="refresh">{{ t("common.retry") }}</UiButton>
    </UiAlert>
    <p v-if="!round && !loadError" role="status" class="text-sm text-muted-foreground">{{ t("common.loading") }}</p>

    <template v-if="round">
      <div class="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h1 class="flex items-center gap-2 text-2xl font-semibold">
            <CalendarClock class="size-6 text-muted-foreground" aria-hidden="true" />
            {{ round.name }}
            <UiBadge :tone="round.enabled ? 'success' : 'neutral'">{{ round.enabled ? t("schedules.on") : t("schedules.off") }}</UiBadge>
          </h1>
          <p class="mt-1 text-sm" data-testid="detail-when">{{ whenText }}</p>
          <p v-if="round.node_name || round.destination_name" class="text-sm" data-testid="detail-scope">
            <template v-if="round.node_name">{{ t("schedules.scope.wholeNode", { node: round.node_name }) }}. </template>
            <template v-if="round.destination_name">{{ t("schedules.scope.allTo", { destination: round.destination_name }) }}</template>
          </p>
          <p class="text-sm text-muted-foreground">
            {{
              t("schedules.detail.ping", {
                success: round.ping_success_set ? `${t("schedules.detail.pingSet")} (${round.ping_success_hint})` : t("schedules.detail.pingUnset"),
                failure: round.ping_failure_set ? `${t("schedules.detail.pingSet")} (${round.ping_failure_hint})` : t("schedules.detail.pingUnset"),
              })
            }}
          </p>
        </div>
        <div v-if="admin" class="flex flex-wrap gap-2">
          <UiButton :disabled="!round.items.length" data-testid="detail-run" @click="confirmRun = true">
            <Play class="size-4" aria-hidden="true" />
            {{ t("schedules.runNow") }}
          </UiButton>
          <UiButton variant="secondary" data-testid="detail-edit" @click="editorOpen = true">
            <Pencil class="size-4" aria-hidden="true" />
            {{ t("schedules.detail.edit") }}
          </UiButton>
          <UiButton variant="danger" data-testid="detail-delete" @click="(deleteName = ''), (deleteOpen = true)">
            <Trash2 class="size-4" aria-hidden="true" />
            {{ t("schedules.detail.delete") }}
          </UiButton>
        </div>
      </div>
      <UiAlert v-if="actionError" variant="error" data-testid="detail-error">{{ actionError }}</UiAlert>

      <UiAlert v-for="name in waiting" :key="name" variant="warning" data-testid="detail-waiting">
        {{ t("schedules.scope.waiting", { stack: name }) }}
      </UiAlert>

      <UiAlert v-if="round.warnings.length" variant="warning" :title="t('schedules.warnings.title')" data-testid="detail-warnings">
        <ul class="list-disc space-y-1 pl-5">
          <li v-for="(w, i) in round.warnings" :key="i">{{ warningText(w) }}</li>
        </ul>
      </UiAlert>

      <div class="grid gap-6 lg:grid-cols-2">
        <section aria-labelledby="detail-items" class="space-y-2">
          <h2 id="detail-items" class="text-lg font-semibold">{{ t("schedules.detail.items") }}</h2>
          <ol class="divide-y divide-border rounded-xl border border-border bg-card">
            <li v-for="item in round.items" :key="item.stack_id" class="flex items-center gap-2 px-4 py-2 text-sm">
              <span class="w-6 text-muted-foreground">{{ item.position + 1 }}.</span>
              <RouterLink :to="{ name: 'stack', params: { id: item.stack_id } }" class="font-medium text-primary hover:underline">
                {{ item.stack_name }}
              </RouterLink>
              <span class="text-muted-foreground">{{ t("schedules.editor.node", { node: item.node_name ?? "" }) }}</span>
            </li>
          </ol>
          <p v-if="leftOut.length" class="text-sm text-muted-foreground" data-testid="detail-excluded">
            {{ t("schedules.scope.excluded", { stacks: leftOut.join(", ") }) }}
          </p>
        </section>
        <section aria-labelledby="detail-next" class="space-y-2">
          <h2 id="detail-next" class="text-lg font-semibold">{{ t("schedules.detail.nextRuns") }}</h2>
          <p v-if="!round.enabled" class="text-sm text-muted-foreground">{{ t("schedules.notScheduled") }}</p>
          <ul class="space-y-1 text-sm" data-testid="detail-next-runs">
            <li v-for="run in round.next_runs" :key="run.at">{{ formatInZone(run.at, round.time_zone, locale) }}</li>
          </ul>
        </section>
      </div>

      <section aria-labelledby="detail-history" class="space-y-2">
        <h2 id="detail-history" class="text-lg font-semibold">{{ t("schedules.detail.history") }}</h2>
        <p v-if="runs && runs.length === 0" class="text-sm text-muted-foreground" data-testid="detail-no-runs">{{ t("schedules.detail.noRuns") }}</p>
        <div v-else-if="runs" class="overflow-x-auto rounded-xl border border-border bg-card">
          <table class="w-full min-w-[52rem] text-left text-sm" data-testid="detail-runs">
            <thead class="border-b border-border text-xs text-muted-foreground uppercase">
              <tr>
                <th scope="col" class="px-4 py-2.5 font-medium">{{ t("schedules.detail.columns.planned") }}</th>
                <th scope="col" class="px-4 py-2.5 font-medium">{{ t("schedules.detail.columns.trigger") }}</th>
                <th scope="col" class="px-4 py-2.5 font-medium">{{ t("schedules.detail.columns.status") }}</th>
                <th scope="col" class="px-4 py-2.5 font-medium">{{ t("schedules.detail.columns.duration") }}</th>
                <th scope="col" class="px-4 py-2.5 font-medium">{{ t("schedules.detail.columns.counts") }}</th>
                <th scope="col" class="px-4 py-2.5 font-medium">{{ t("schedules.detail.columns.ping") }}</th>
              </tr>
            </thead>
            <tbody class="divide-y divide-border">
              <tr v-for="r in runs" :key="r.id" :data-testid="`run-${r.id}`">
                <td class="px-4 py-2.5 whitespace-nowrap">
                  <RouterLink :to="{ name: 'schedule-run', params: { id: r.id } }" class="text-primary hover:underline">
                    {{ formatInZone(r.planned_at, r.time_zone, locale) }}
                  </RouterLink>
                </td>
                <td class="px-4 py-2.5">{{ triggerText(r) }}</td>
                <td class="px-4 py-2.5">
                  <UiBadge :tone="runLook(r.status).tone" :icon="runLook(r.status).icon">{{ t(`schedules.status.${r.status}`) }}</UiBadge>
                  <span v-if="r.status === 'skipped'" class="mt-1 block text-xs text-muted-foreground" data-testid="run-skipped-text">
                    {{ skippedText(r) }}
                  </span>
                </td>
                <td class="px-4 py-2.5 whitespace-nowrap">{{ shortDuration(r.duration_s) || "–" }}</td>
                <td class="px-4 py-2.5">
                  {{ r.status === "skipped" ? "–" : t("schedules.detail.counts", { ok: r.succeeded, failed: r.failed + r.unknown, skipped: r.skipped + r.cancelled }) }}
                </td>
                <td class="px-4 py-2.5" data-testid="run-ping">{{ pingText(r) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>

      <ScheduleEditor v-if="admin" v-model:open="editorOpen" :schedule="round" :installation-zone="installationZone" @saved="saved" />

      <UiDialog v-model:open="confirmRun" :title="t('schedules.runNowTitle')" :description="t('schedules.runNowText', { n: round.items.length })">
        <div class="flex justify-end gap-2">
          <UiButton variant="secondary" @click="confirmRun = false">{{ t("schedules.editor.cancel") }}</UiButton>
          <UiButton :loading="starting" data-testid="detail-run-confirm" @click="runNow">{{ t("schedules.runNow") }}</UiButton>
        </div>
      </UiDialog>

      <UiDialog v-model:open="deleteOpen" :title="t('schedules.detail.deleteTitle')" :description="t('schedules.detail.deleteText')">
        <form class="space-y-4" @submit.prevent="remove">
          <UiInput v-model="deleteName" :label="t('schedules.detail.deleteName')" autocomplete="off" data-testid="delete-name" />
          <div class="flex justify-end gap-2">
            <UiButton variant="secondary" @click="deleteOpen = false">{{ t("schedules.editor.cancel") }}</UiButton>
            <UiButton type="submit" variant="danger" :loading="deleting" :disabled="deleteName !== round.name" data-testid="delete-confirm">
              {{ t("schedules.detail.delete") }}
            </UiButton>
          </div>
        </form>
      </UiDialog>
    </template>
  </div>
</template>
