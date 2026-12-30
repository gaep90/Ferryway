<script setup lang="ts">
import { CalendarClock, Play, Plus } from "@lucide/vue";
import { computed, onMounted, ref } from "vue";
import { useI18n } from "vue-i18n";
import { useRoute, useRouter } from "vue-router";
import { type ScheduleDetail, type ScheduleSettings, type ScheduleSummary, schedulesApi } from "@/api/schedules";
import EmptyState from "@/components/EmptyState.vue";
import ScheduleEditor from "@/components/schedules/ScheduleEditor.vue";
import ScheduleSettingsCard from "@/components/schedules/ScheduleSettingsCard.vue";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiBadge from "@/components/ui/UiBadge.vue";
import UiButton from "@/components/ui/UiButton.vue";
import UiDialog from "@/components/ui/UiDialog.vue";
import UiSwitch from "@/components/ui/UiSwitch.vue";
import { useLocale } from "@/i18n";
import { type PollRun, usePolling } from "@/lib/polling";
import { browserZone, daysText, formatInZone, runLook, SCHEDULES_POLL_MS, scheduleErrorKey } from "@/lib/schedules";
import { useAuthStore } from "@/stores/auth";

/** The Rounds page (specification, "Pianificazioni"): list, editor, "run now", settings. */
const { t } = useI18n();
const { locale } = useLocale();
const auth = useAuthStore();
const route = useRoute();
const router = useRouter();
const admin = computed(() => auth.isAdmin);

const rounds = ref<ScheduleSummary[] | null>(null);
const settings = ref<ScheduleSettings | null>(null);
const loadError = ref("");
const actionError = ref("");

async function load(run: PollRun = { background: false }) {
  try {
    rounds.value = await schedulesApi.list({ background: run.background });
    if (settings.value === null) settings.value = await schedulesApi.settings();
    loadError.value = "";
  } catch (err) {
    loadError.value = t(scheduleErrorKey(err));
  }
}
const { refresh } = usePolling(load, SCHEDULES_POLL_MS);

const localZone = browserZone();
function whenText(r: ScheduleSummary): string {
  return t("schedules.when", { time: r.time, days: daysText(t, r.weekdays, locale.value), zone: r.time_zone });
}
function nextText(r: ScheduleSummary): string {
  if (!r.next_run_at) return t("schedules.notScheduled");
  return t("schedules.nextIn", { at: formatInZone(r.next_run_at, r.time_zone, locale.value), zone: r.time_zone });
}
function browserText(r: ScheduleSummary): string {
  if (!r.next_run_at || !localZone || localZone === r.time_zone) return "";
  const here = formatInZone(r.next_run_at, localZone, locale.value);
  return here === formatInZone(r.next_run_at, r.time_zone, locale.value) ? "" : t("schedules.nextBrowser", { at: here });
}

const busy = ref<string | null>(null);
async function setEnabled(r: ScheduleSummary, value: boolean) {
  busy.value = r.id;
  actionError.value = "";
  try {
    await schedulesApi.update(r.id, { enabled: value });
    await refresh();
  } catch (err) {
    actionError.value = t(scheduleErrorKey(err));
  } finally {
    busy.value = null;
  }
}

const editorOpen = ref(false);
onMounted(() => {
  // The Overview's invitation opens the editor straight away, once.
  if (!admin.value || route.query.new !== "1") return;
  editorOpen.value = true;
  void router.replace({ query: {} });
});
function created(s: ScheduleDetail) {
  void router.push({ name: "schedule", params: { id: s.id } });
}

const confirmRun = ref<ScheduleSummary | null>(null);
const confirmOpen = computed({
  get: () => confirmRun.value !== null,
  set: (v: boolean) => {
    if (!v) confirmRun.value = null;
  },
});
const starting = ref(false);
async function runNow() {
  const r = confirmRun.value;
  if (!r) return;
  starting.value = true;
  actionError.value = "";
  try {
    const { run_id } = await schedulesApi.runNow(r.id);
    confirmRun.value = null;
    await router.push({ name: "schedule-run", params: { id: run_id } });
  } catch (err) {
    actionError.value = t(scheduleErrorKey(err));
    confirmRun.value = null;
  } finally {
    starting.value = false;
  }
}
</script>

<template>
  <div class="space-y-6" data-testid="schedules-view">
    <div class="flex flex-wrap items-start justify-between gap-3">
      <div>
        <h1 class="flex items-center gap-2 text-2xl font-semibold">
          <CalendarClock class="size-6 text-muted-foreground" aria-hidden="true" />
          {{ t("schedules.title") }}
        </h1>
        <p class="mt-1 max-w-3xl text-sm text-muted-foreground">{{ t("schedules.intro") }}</p>
      </div>
      <UiButton v-if="admin" data-testid="schedule-add" @click="editorOpen = true">
        <Plus class="size-4" aria-hidden="true" />
        {{ t("schedules.add") }}
      </UiButton>
    </div>

    <UiAlert v-if="loadError" variant="error">
      <p>{{ loadError }}</p>
      <UiButton class="mt-3" variant="secondary" size="sm" @click="refresh">{{ t("common.retry") }}</UiButton>
    </UiAlert>
    <UiAlert v-if="actionError" variant="error" data-testid="schedules-error">{{ actionError }}</UiAlert>

    <p v-if="rounds === null && !loadError" role="status" class="text-sm text-muted-foreground">{{ t("common.loading") }}</p>
    <EmptyState v-else-if="rounds && rounds.length === 0" name="no-schedules">
      <p class="text-sm text-muted-foreground" data-testid="schedules-empty">
        {{ t("schedules.empty") }}
      </p>
    </EmptyState>
    <div v-else-if="rounds" class="overflow-x-auto rounded-xl border border-border bg-card">
      <table class="w-full min-w-[52rem] text-left text-sm" data-testid="schedules-table">
        <thead class="border-b border-border text-xs text-muted-foreground uppercase">
          <tr>
            <th scope="col" class="px-4 py-2.5 font-medium">{{ t("schedules.columns.name") }}</th>
            <th scope="col" class="px-4 py-2.5 font-medium">{{ t("schedules.columns.when") }}</th>
            <th scope="col" class="px-4 py-2.5 font-medium">{{ t("schedules.columns.next") }}</th>
            <th scope="col" class="px-4 py-2.5 font-medium">{{ t("schedules.columns.last") }}</th>
            <th scope="col" class="px-4 py-2.5 font-medium">{{ t("schedules.columns.enabled") }}</th>
            <th v-if="admin" scope="col" class="px-4 py-2.5 font-medium">{{ t("schedules.columns.actions") }}</th>
          </tr>
        </thead>
        <tbody class="divide-y divide-border">
          <tr v-for="r in rounds" :key="r.id" :data-testid="`schedule-${r.id}`">
            <td class="px-4 py-2.5">
              <RouterLink :to="{ name: 'schedule', params: { id: r.id } }" class="font-medium text-primary hover:underline">
                {{ r.name }}
              </RouterLink>
              <span class="block text-xs text-muted-foreground">{{
                r.node_name ? t("schedules.scope.wholeNode", { node: r.node_name }) : t("schedules.stacksCount", { n: r.item_count })
              }}</span>
            </td>
            <td class="px-4 py-2.5" data-testid="schedule-when">{{ whenText(r) }}</td>
            <td class="px-4 py-2.5" data-testid="schedule-next">
              {{ nextText(r) }}
              <span v-if="browserText(r)" class="block text-xs text-muted-foreground">{{ browserText(r) }}</span>
            </td>
            <td class="px-4 py-2.5">
              <RouterLink v-if="r.last_run" :to="{ name: 'schedule-run', params: { id: r.last_run.id } }" data-testid="schedule-last">
                <UiBadge :tone="runLook(r.last_run.status).tone" :icon="runLook(r.last_run.status).icon">
                  {{ t(`schedules.status.${r.last_run.status}`) }}
                </UiBadge>
              </RouterLink>
              <span v-else class="text-muted-foreground">{{ t("schedules.neverRun") }}</span>
            </td>
            <td class="px-4 py-2.5">
              <UiSwitch
                v-if="admin"
                :checked="r.enabled"
                :busy="busy === r.id"
                :label="t('schedules.enabledLabel', { name: r.name })"
                :on-text="t('schedules.on')"
                :off-text="t('schedules.off')"
                :data-testid="`schedule-enabled-${r.id}`"
                @change="(v: boolean) => setEnabled(r, v)"
              />
              <span v-else>{{ r.enabled ? t("schedules.on") : t("schedules.off") }}</span>
            </td>
            <td v-if="admin" class="px-4 py-2.5">
              <UiButton size="sm" variant="secondary" :disabled="!r.item_count" :data-testid="`schedule-run-${r.id}`" @click="confirmRun = r">
                <Play class="size-4" aria-hidden="true" />
                {{ t("schedules.runNow") }}
              </UiButton>
            </td>
          </tr>
        </tbody>
      </table>
    </div>

    <ScheduleSettingsCard v-if="settings" :settings="settings" :admin="admin" @saved="(s) => (settings = s)" />

    <ScheduleEditor
      v-if="admin"
      v-model:open="editorOpen"
      :schedule="null"
      :installation-zone="settings?.installation_time_zone ?? 'UTC'"
      @saved="created"
    />

    <UiDialog
      v-model:open="confirmOpen"
      :title="t('schedules.runNowTitle')"
      :description="t('schedules.runNowText', { n: confirmRun?.item_count ?? 0 })"
    >
      <div class="flex justify-end gap-2">
        <UiButton variant="secondary" @click="confirmRun = null">{{ t("schedules.editor.cancel") }}</UiButton>
        <UiButton :loading="starting" data-testid="schedule-run-confirm" @click="runNow">{{ t("schedules.runNow") }}</UiButton>
      </div>
    </UiDialog>
  </div>
</template>
