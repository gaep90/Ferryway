<script setup lang="ts">
import { CalendarClock, Play, Wrench } from "@lucide/vue";
import { computed, reactive, ref } from "vue";
import { useI18n } from "vue-i18n";
import type { DefaultRetention, MaintenanceState } from "@/api/maintenance";
import { maintenanceApi } from "@/api/maintenance";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiBadge from "@/components/ui/UiBadge.vue";
import UiButton from "@/components/ui/UiButton.vue";
import UiDialog from "@/components/ui/UiDialog.vue";
import UiInput from "@/components/ui/UiInput.vue";
import UiSelect from "@/components/ui/UiSelect.vue";
import { useLocale } from "@/i18n";
import { formatDateTime } from "@/lib/format";
import {
  COUNT_FIELDS,
  type CountField,
  countsForm,
  MAINTENANCE_POLL_MS,
  maintenanceErrorKey,
  parseCounts,
  WEEKDAYS,
} from "@/lib/maintenance";
import { type PollRun, usePolling } from "@/lib/polling";

/** Settings → Maintenance: the window, the installation default retention, the passes and
 * "run maintenance now". Observers read; admins change. */
defineProps<{ admin: boolean }>();
const { t } = useI18n();
const { locale } = useLocale();

const state = ref<MaintenanceState | null>(null);
const defaults = ref<DefaultRetention | null>(null);
const loadError = ref("");
const day = ref("6");
const at = ref("05:00");
const form = reactive<Record<CountField, string>>({ keep_last: "0", daily: "7", weekly: "4", monthly: "6", yearly: "0" });
let loaded = false;

async function load(run: PollRun = { background: false }) {
  try {
    state.value = await maintenanceApi.state({ background: run.background });
    if (!loaded) {
      defaults.value = await maintenanceApi.defaultRetention();
      day.value = String(state.value.window.weekday);
      at.value = state.value.window.at;
      Object.assign(form, countsForm(defaults.value.policy));
      loaded = true;
    }
    loadError.value = "";
  } catch (err) {
    loadError.value = t(maintenanceErrorKey(err));
  }
}
const { refresh } = usePolling(load, MAINTENANCE_POLL_MS);

const dayOptions = computed(() => WEEKDAYS.map((d) => ({ value: String(d), label: t(`maintenance.weekdays.d${d}`) })));
const timeValid = computed(() => /^(?:[01][0-9]|2[0-3]):[0-5][0-9]$/.test(at.value.trim()));
const counts = computed(() => {
  const s = state.value?.counts;
  return s
    ? t("maintenance.settings.counts", {
        to_verify: s.to_verify,
        not_checked: s.not_checked_14d,
        prune_failed: s.prune_failed,
        unknown: s.unknown_copies,
      })
    : "";
});

const message = ref("");
const error = ref("");
const busy = ref(false);

async function saveWindow() {
  message.value = "";
  error.value = "";
  if (!timeValid.value) {
    error.value = t("maintenance.settings.invalidTime");
    return;
  }
  busy.value = true;
  try {
    state.value = await maintenanceApi.saveWindow(Number(day.value), at.value.trim());
    message.value = t("maintenance.settings.windowSaved");
  } catch (err) {
    error.value = t(maintenanceErrorKey(err));
  } finally {
    busy.value = false;
  }
}

const affectedOpen = ref(false);
const affected = ref<DefaultRetention | null>(null);
const defaultsInvalid = computed(() => parseCounts(form) === null);

async function askDefault() {
  message.value = "";
  error.value = "";
  const policy = parseCounts(form);
  if (!policy) {
    error.value = t("maintenance.retention.invalid");
    return;
  }
  try {
    affected.value = await maintenanceApi.previewDefault(policy);
    affectedOpen.value = true;
  } catch (err) {
    error.value = t(maintenanceErrorKey(err));
  }
}

async function saveDefault() {
  const policy = parseCounts(form);
  if (!policy) return;
  error.value = "";
  busy.value = true;
  try {
    defaults.value = await maintenanceApi.saveDefault(policy);
    affectedOpen.value = false;
    message.value = t("maintenance.settings.defaultSaved");
  } catch (err) {
    error.value = t(maintenanceErrorKey(err));
  } finally {
    busy.value = false;
  }
}

async function runNow() {
  message.value = "";
  error.value = "";
  try {
    await maintenanceApi.runNow();
    message.value = t("maintenance.settings.runStarted");
    await refresh();
  } catch (err) {
    error.value = t(maintenanceErrorKey(err));
  }
}

function stateTone(s: string): "success" | "warning" | "info" | "neutral" {
  return s === "done" ? "success" : s === "incomplete" ? "warning" : s === "running" ? "info" : "neutral";
}
</script>

<template>
  <section
    class="space-y-5 rounded-xl border border-border bg-card p-5"
    aria-labelledby="maintenance-settings-title"
    data-testid="maintenance-settings"
  >
    <div>
      <h2 id="maintenance-settings-title" class="flex items-center gap-2 text-lg font-semibold">
        <Wrench class="size-5 text-muted-foreground" aria-hidden="true" />
        {{ t("maintenance.settings.title") }}
      </h2>
      <p class="mt-1 text-sm text-muted-foreground">{{ t("maintenance.settings.intro") }}</p>
      <p v-if="counts" class="mt-1 text-sm" data-testid="maintenance-counts">{{ counts }}</p>
    </div>
    <UiAlert v-if="loadError" variant="error">{{ loadError }}</UiAlert>
    <UiAlert v-if="message" variant="success" data-testid="maintenance-message">{{ message }}</UiAlert>
    <UiAlert v-if="error" variant="error" data-testid="maintenance-error">{{ error }}</UiAlert>

    <div v-if="state" class="space-y-3">
      <h3 class="flex items-center gap-2 font-semibold">
        <CalendarClock class="size-4 text-muted-foreground" aria-hidden="true" />
        {{ t("maintenance.settings.windowTitle") }}
      </h3>
      <form v-if="admin" class="flex flex-wrap items-end gap-3" novalidate @submit.prevent="saveWindow">
        <UiSelect v-model="day" :label="t('maintenance.settings.day')" :options="dayOptions" data-testid="window-day" />
        <UiInput
          v-model="at"
          :label="t('maintenance.settings.time')"
          :error="timeValid ? '' : t('maintenance.settings.invalidTime')"
          data-testid="window-time"
        />
        <UiButton type="submit" :loading="busy" data-testid="window-save">{{ t("maintenance.settings.saveWindow") }}</UiButton>
      </form>
      <p v-else class="text-sm" data-testid="window-readonly">
        {{ t(`maintenance.weekdays.d${state.window.weekday}`) }} {{ state.window.at }}
      </p>
      <p class="text-sm text-muted-foreground">
        {{ t("maintenance.settings.zone", { zone: state.window.time_zone }) }}
        <span data-testid="window-next">{{ t("maintenance.settings.next", { date: formatDateTime(state.next_window_at, locale) }) }}</span>
      </p>
    </div>

    <div v-if="defaults" class="space-y-3">
      <h3 class="font-semibold">{{ t("maintenance.settings.defaultTitle") }}</h3>
      <p class="text-sm text-muted-foreground">
        {{ t("maintenance.settings.defaultIntro") }} {{ t("maintenance.retention.periodsHint") }}
      </p>
      <form v-if="admin" class="space-y-3" novalidate @submit.prevent="askDefault">
        <div class="grid gap-3 sm:grid-cols-5">
          <UiInput
            v-for="f in COUNT_FIELDS"
            :key="f"
            v-model="form[f]"
            :label="t(`maintenance.retention.fields.${f}`)"
            :hint="t('maintenance.retention.fieldHint')"
            inputmode="numeric"
            :data-testid="`default-${f}`"
          />
        </div>
        <UiAlert v-if="defaultsInvalid" variant="error">{{ t("maintenance.retention.invalid") }}</UiAlert>
        <UiButton type="submit" :disabled="defaultsInvalid" data-testid="default-save">{{ t("maintenance.settings.saveDefault") }}</UiButton>
      </form>
      <p v-else class="text-sm">{{ t("maintenance.retention.summary", { ...defaults.policy }) }}</p>
    </div>

    <div v-if="state" class="space-y-2">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <h3 class="font-semibold">{{ t("maintenance.settings.passesTitle") }}</h3>
        <UiButton v-if="admin" size="sm" variant="secondary" data-testid="maintenance-run" @click="runNow">
          <Play class="size-4" aria-hidden="true" />{{ t("maintenance.settings.runNow") }}
        </UiButton>
      </div>
      <p v-if="state.passes.length === 0" class="text-sm text-muted-foreground">{{ t("maintenance.settings.passesEmpty") }}</p>
      <div v-else class="overflow-x-auto">
        <table class="w-full min-w-[40rem] text-left text-sm" data-testid="maintenance-passes">
          <thead class="text-xs text-muted-foreground uppercase">
            <tr>
              <th scope="col" class="py-1 pr-3 font-medium">{{ t("maintenance.settings.columns.trigger") }}</th>
              <th scope="col" class="py-1 pr-3 font-medium">{{ t("maintenance.settings.columns.start") }}</th>
              <th scope="col" class="py-1 pr-3 font-medium">{{ t("maintenance.settings.columns.end") }}</th>
              <th scope="col" class="py-1 pr-3 font-medium">{{ t("maintenance.settings.columns.state") }}</th>
              <th scope="col" class="py-1 pr-3 font-medium">{{ t("maintenance.settings.columns.done") }}</th>
              <th scope="col" class="py-1 pr-3 font-medium">{{ t("maintenance.settings.columns.deferred") }}</th>
              <th scope="col" class="py-1 pr-3 font-medium">{{ t("maintenance.settings.columns.skipped") }}</th>
              <th scope="col" class="py-1 font-medium">{{ t("maintenance.settings.columns.failed") }}</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-border">
            <tr v-for="p in state.passes" :key="p.id">
              <td class="py-1 pr-3">{{ t(`maintenance.settings.triggers.${p.trigger}`) }}</td>
              <td class="py-1 pr-3 whitespace-nowrap">{{ formatDateTime(p.started_at ?? p.created_at, locale) }}</td>
              <td class="py-1 pr-3 whitespace-nowrap">{{ p.finished_at ? formatDateTime(p.finished_at, locale) : "–" }}</td>
              <td class="py-1 pr-3">
                <UiBadge :tone="stateTone(p.state)">{{ t(`maintenance.settings.states.${p.state}`) }}</UiBadge>
              </td>
              <td class="py-1 pr-3">{{ p.done }}</td>
              <td class="py-1 pr-3">{{ p.deferred }}</td>
              <td class="py-1 pr-3">{{ p.skipped }}</td>
              <td class="py-1">{{ p.failed }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <UiDialog v-model:open="affectedOpen" :title="t('maintenance.settings.affectedTitle')" :description="t('maintenance.settings.affectedIntro')">
      <div class="space-y-4">
        <ul v-if="affected && affected.stacks.length" class="list-disc pl-5 text-sm" data-testid="default-affected">
          <li v-for="s in affected.stacks" :key="s.stack_id">{{ t("maintenance.settings.affectedRow", { stack: s.stack_name, n: s.would_forget }) }}</li>
        </ul>
        <p v-else class="text-sm">{{ t("maintenance.settings.affectedNone") }}</p>
        <UiAlert v-if="error" variant="error" data-testid="default-error">{{ error }}</UiAlert>
        <div class="flex justify-end gap-2">
          <UiButton variant="secondary" @click="affectedOpen = false">{{ t("common.cancel") }}</UiButton>
          <UiButton :loading="busy" data-testid="default-confirm" @click="saveDefault">{{ t("maintenance.settings.affectedConfirm") }}</UiButton>
        </div>
      </div>
    </UiDialog>
  </section>
</template>
