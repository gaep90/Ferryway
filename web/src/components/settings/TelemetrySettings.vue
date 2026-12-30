<script setup lang="ts">
import { ChartNoAxesColumn } from "@lucide/vue";
import { onMounted, ref } from "vue";
import { useI18n } from "vue-i18n";
import { telemetryApi } from "@/api/endpoints";
import type { TelemetryState } from "@/api/types";
import StepUpDialog from "@/components/StepUpDialog.vue";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiSwitch from "@/components/ui/UiSwitch.vue";
import { useLocale } from "@/i18n";
import { errorKey } from "@/lib/errors";
import { formatDateTime } from "@/lib/format";

/** Settings → Telemetry (phase 3), administrators only: off by default, with the exact message. */
const { t } = useI18n();
const { locale } = useLocale();

const state = ref<TelemetryState | null>(null);
const error = ref("");
const message = ref("");
const asking = ref(false);
const wanted = ref(false);

onMounted(async () => {
  try {
    state.value = await telemetryApi.read();
  } catch (err) {
    error.value = t(errorKey(err));
  }
});

function ask(on: boolean) {
  message.value = "";
  wanted.value = on;
  asking.value = true;
}

async function save(code: string) {
  state.value = await telemetryApi.save(wanted.value, code);
}
</script>

<template>
  <section
    class="space-y-4 rounded-xl border border-border bg-card p-5"
    aria-labelledby="telemetry-title"
    data-testid="telemetry-settings"
  >
    <div>
      <h2 id="telemetry-title" class="flex items-center gap-2 text-lg font-semibold">
        <ChartNoAxesColumn class="size-5 text-muted-foreground" aria-hidden="true" />
        {{ t("settings.telemetry.title") }}
      </h2>
      <p class="mt-1 text-sm text-muted-foreground">{{ t("settings.telemetry.intro") }}</p>
    </div>
    <UiAlert v-if="error" variant="error">{{ error }}</UiAlert>
    <UiAlert v-if="message" variant="success">{{ message }}</UiAlert>
    <template v-if="state">
      <p v-if="!state.receiver && !state.enabled" class="text-sm" data-testid="telemetry-absent">
        {{ t("settings.telemetry.absent") }}
      </p>
      <div v-else class="flex items-center gap-3 text-sm font-medium">
        <span>{{ t("settings.telemetry.enabled") }}</span>
        <UiSwitch
          :checked="state.enabled"
          :label="t('settings.telemetry.enabled')"
          :on-text="t('settings.telemetry.on')"
          :off-text="t('settings.telemetry.off')"
          data-testid="telemetry-enabled"
          @change="ask($event)"
        />
      </div>
      <div class="text-sm">
        <p class="font-medium">{{ t("settings.telemetry.preview") }}</p>
        <pre class="mt-2 overflow-x-auto rounded-md bg-muted p-3 font-mono text-xs" data-testid="telemetry-message">{{
          JSON.stringify(state.message, null, 2)
        }}</pre>
        <p v-if="!state.enabled" class="mt-2 text-muted-foreground">{{ t("settings.telemetry.identifier") }}</p>
        <p v-if="state.receiver" class="mt-2 break-words text-muted-foreground">
          {{ t("settings.telemetry.receiver", { url: state.receiver }) }}
        </p>
        <p v-if="state.last_sent_at" class="mt-2 text-muted-foreground">
          {{ t("settings.telemetry.last", { time: formatDateTime(state.last_sent_at, locale) }) }}
        </p>
      </div>
    </template>
    <StepUpDialog
      v-model:open="asking"
      mode="run"
      :summary="t(wanted ? 'settings.telemetry.summaryOn' : 'settings.telemetry.summaryOff')"
      :action="save"
      :confirm-label="t('common.save')"
      @done="message = t('settings.telemetry.saved')"
    />
  </section>
</template>
