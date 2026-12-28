<script setup lang="ts">
import { computed, reactive, ref, watch } from "vue";
import { useI18n } from "vue-i18n";
import { portainerApi } from "@/api/endpoints";
import type { PortainerBackupSettings, PortainerInstance } from "@/api/types";
import StepUpDialog from "@/components/StepUpDialog.vue";
import UiButton from "@/components/ui/UiButton.vue";
import UiDialog from "@/components/ui/UiDialog.vue";
import UiInput from "@/components/ui/UiInput.vue";
import { useLocale } from "@/i18n";
import { COUNT_FIELDS, type CountField, countsForm, parseCounts } from "@/lib/maintenance";
import { ALL_DAYS, dayName, isTime, WORK_DAYS } from "@/lib/schedules";

/** On/off, time, days and copies to keep of one instance's configuration backup: one form, one
 * save, one step-up code. */
const open = defineModel<boolean>("open", { required: true });
const props = defineProps<{ instance: PortainerInstance; settings: PortainerBackupSettings; zone: string }>();
const emit = defineEmits<{ saved: [] }>();
const { t } = useI18n();
const { locale } = useLocale();

const enabled = ref(true);
const at = ref("");
const days = ref<number[]>([]);
const keep = reactive<Record<CountField, string>>({ keep_last: "0", daily: "0", weekly: "0", monthly: "0", yearly: "0" });
const checked = ref(false);

function reset() {
  const s = props.settings;
  enabled.value = s.enabled;
  at.value = s.at;
  days.value = [...s.weekdays];
  Object.assign(keep, countsForm(s.keep));
  checked.value = false;
}

const stepUpOpen = ref(false);
/** Back from the step-up dialog without a save: what was typed is still there. */
let returning = false;
watch(
  open,
  (isOpen) => {
    if (isOpen && !returning) reset();
    returning = false;
  },
  { immediate: true },
);

const errors = computed(() => ({
  at: isTime(at.value.trim()) ? "" : t("portainer.backup.form.timeInvalid"),
  days: days.value.length ? "" : t("schedules.editor.daysInvalid"),
  keep: parseCounts(keep) ? "" : t("maintenance.retention.invalid"),
}));
const shown = (field: keyof typeof errors.value) => (checked.value ? errors.value[field] : "");

function toggleDay(day: number) {
  days.value = days.value.includes(day) ? days.value.filter((d) => d !== day) : [...days.value, day].sort((a, b) => a - b);
}

let saved = false;
function submit() {
  checked.value = true;
  if (Object.values(errors.value).some(Boolean)) return;
  saved = false;
  open.value = false;
  stepUpOpen.value = true;
}

async function save(code: string) {
  await portainerApi.saveBackupSettings(
    props.instance.id,
    { enabled: enabled.value, at: at.value.trim(), weekdays: [...days.value], keep: parseCounts(keep)! },
    code,
  );
  saved = true;
}

watch(stepUpOpen, (isOpen) => {
  if (isOpen || saved) return;
  returning = true;
  open.value = true;
});
</script>

<template>
  <UiDialog
    v-model:open="open"
    wide
    :title="t('portainer.backup.form.title', { name: instance.name })"
    :description="t('portainer.backup.form.intro')"
  >
    <form class="space-y-5" novalidate data-testid="backup-form" @submit.prevent="submit">
      <label class="flex items-start gap-2 text-sm">
        <input v-model="enabled" type="checkbox" class="mt-0.5 size-4 accent-primary" data-testid="backup-enabled" />
        <span class="font-medium">{{ t("portainer.backup.form.enabled") }}</span>
      </label>
      <UiInput
        v-model="at"
        :label="t('portainer.backup.form.time')"
        :hint="zone ? t('portainer.backup.form.timeHintZone', { zone }) : t('portainer.backup.form.timeHint')"
        :error="shown('at')"
        inputmode="numeric"
        maxlength="5"
        autocomplete="off"
        data-testid="backup-time"
      />
      <fieldset class="space-y-2">
        <legend class="text-sm font-medium">{{ t("schedules.editor.days") }}</legend>
        <div class="flex flex-wrap gap-2">
          <label v-for="day in ALL_DAYS" :key="day" class="inline-flex items-center gap-1.5 rounded-lg border border-input px-2.5 py-1 text-sm">
            <input type="checkbox" class="size-4 accent-primary" :checked="days.includes(day)" :data-testid="`backup-day-${day}`" @change="toggleDay(day)" />
            {{ dayName(day, locale, "long") }}
          </label>
        </div>
        <div class="flex flex-wrap gap-2">
          <UiButton size="sm" variant="secondary" @click="days = [...ALL_DAYS]">{{ t("schedules.editor.everyDay") }}</UiButton>
          <UiButton size="sm" variant="secondary" @click="days = [...WORK_DAYS]">{{ t("schedules.editor.workDays") }}</UiButton>
        </div>
        <p v-if="shown('days')" class="text-sm text-danger" role="alert">{{ shown("days") }}</p>
      </fieldset>
      <fieldset class="space-y-2">
        <legend class="text-sm font-medium">{{ t("portainer.backup.form.keep") }}</legend>
        <p class="text-xs text-muted-foreground">{{ t("portainer.backup.form.keepHint") }}</p>
        <div class="grid grid-cols-2 gap-3 sm:grid-cols-5">
          <UiInput
            v-for="f in COUNT_FIELDS"
            :key="f"
            v-model="keep[f]"
            :label="t(`maintenance.retention.fields.${f}`)"
            inputmode="numeric"
            maxlength="4"
            autocomplete="off"
            :data-testid="`backup-keep-${f}`"
          />
        </div>
        <p v-if="shown('keep')" class="text-sm text-danger" role="alert">{{ shown("keep") }}</p>
      </fieldset>
      <div class="flex flex-wrap justify-end gap-2">
        <UiButton variant="secondary" @click="open = false">{{ t("common.cancel") }}</UiButton>
        <UiButton type="submit" data-testid="backup-submit">{{ t("common.continue") }}</UiButton>
      </div>
    </form>
  </UiDialog>
  <StepUpDialog
    v-model:open="stepUpOpen"
    :summary="t('portainer.backup.form.summary', { name: instance.name })"
    :confirm-label="t('portainer.backup.form.save')"
    :action="save"
    error-context="portainerBackup"
    @done="emit('saved')"
  />
</template>
