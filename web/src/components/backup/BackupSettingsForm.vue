<script setup lang="ts">
import { Timer } from "@lucide/vue";
import { ref, watch } from "vue";
import { useI18n } from "vue-i18n";
import { backupApi } from "@/api/endpoints";
import type { StackDetail } from "@/api/types";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiButton from "@/components/ui/UiButton.vue";
import UiInput from "@/components/ui/UiInput.vue";
import UiSwitch from "@/components/ui/UiSwitch.vue";
import { backupErrorKey } from "@/lib/activity";

/** Downtime limit, health wait and safety option of a stack (admins change them; observers read them). */
const props = defineProps<{ stack: StackDetail; admin: boolean }>();
const emit = defineEmits<{ updated: [patch: Partial<StackDetail>] }>();
const { t } = useI18n();

const DEFAULT_DOWNTIME = 30;
const DEFAULT_HEALTH = 5;
const downtime = ref("");
const health = ref("");
const fullCheck = ref(false);
const busy = ref(false);
const message = ref<{ ok: boolean; text: string } | null>(null);

function reset() {
  downtime.value = String(props.stack.max_downtime_minutes ?? DEFAULT_DOWNTIME);
  health.value = String(props.stack.health_timeout_minutes ?? DEFAULT_HEALTH);
  fullCheck.value = props.stack.full_check ?? false;
}
reset();
// One getter per value: an array built inside a getter is new, so "changed", at every refresh of
// the stack, and what is being typed would be replaced.
watch(
  [() => props.stack.id, () => props.stack.max_downtime_minutes, () => props.stack.health_timeout_minutes, () => props.stack.full_check],
  reset,
);

function whole(text: string, max: number): number | null {
  if (!/^\d{1,4}$/.test(text.trim())) return null;
  const n = Number(text.trim());
  return n >= 1 && n <= max ? n : null;
}

async function save() {
  message.value = null;
  const d = whole(downtime.value, 1440);
  const h = whole(health.value, 60);
  if (d === null || h === null) {
    message.value = { ok: false, text: t("backup.settings.invalid") };
    return;
  }
  busy.value = true;
  try {
    const answer = await backupApi.saveSettings(props.stack.id, {
      max_downtime_minutes: d,
      health_timeout_minutes: h,
      full_check: fullCheck.value,
    });
    emit("updated", answer);
    message.value = { ok: true, text: t("backup.settings.saved") };
  } catch (err) {
    message.value = { ok: false, text: t(backupErrorKey(err)) };
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <section
    id="backup-settings"
    class="space-y-4 rounded-xl border border-border bg-card p-5"
    aria-labelledby="backup-settings-title"
    data-testid="backup-settings"
  >
    <div>
      <h3 id="backup-settings-title" class="flex items-center gap-2 text-lg font-semibold">
        <Timer class="size-5 text-muted-foreground" aria-hidden="true" />
        {{ t("backup.settings.title") }}
      </h3>
      <p class="mt-1 max-w-3xl text-sm text-muted-foreground">{{ t("backup.settings.intro") }}</p>
    </div>
    <form v-if="admin" class="grid max-w-2xl gap-4 sm:grid-cols-2" novalidate @submit.prevent="save">
      <UiInput
        v-model="downtime"
        :label="t('backup.settings.downtime')"
        :hint="t('backup.settings.downtimeHint')"
        inputmode="numeric"
        data-testid="backup-downtime"
      />
      <UiInput v-model="health" :label="t('backup.settings.health')" :hint="t('backup.settings.healthHint')" inputmode="numeric" data-testid="backup-health" />
      <div class="space-y-1.5 sm:col-span-2">
        <p class="text-sm font-medium">{{ t("backup.settings.fullCheck") }}</p>
        <UiSwitch
          :checked="fullCheck"
          :label="t('backup.settings.fullCheck')"
          :on-text="t('backup.settings.on')"
          :off-text="t('backup.settings.off')"
          aria-describedby="backup-full-check-hint"
          data-testid="backup-full-check"
          @change="fullCheck = $event"
        />
        <p id="backup-full-check-hint" class="text-sm text-muted-foreground">{{ t("backup.settings.fullCheckHint") }}</p>
      </div>
      <div class="sm:col-span-2">
        <UiButton type="submit" :loading="busy" data-testid="backup-settings-save">{{ t("backup.settings.save") }}</UiButton>
      </div>
    </form>
    <p v-else class="text-sm" data-testid="backup-settings-readonly">
      {{ t("backup.settings.readOnly", { downtime, health, fullCheck: t(fullCheck ? "backup.settings.on" : "backup.settings.off").toLowerCase() }) }}
    </p>
    <UiAlert v-if="message" :variant="message.ok ? 'success' : 'error'" data-testid="backup-settings-message">{{ message.text }}</UiAlert>
  </section>
</template>
