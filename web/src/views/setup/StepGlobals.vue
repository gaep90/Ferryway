<script setup lang="ts">
import { reactive, ref } from "vue";
import { useI18n } from "vue-i18n";
import { setupApi } from "@/api/endpoints";
import type { Language } from "@/api/types";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiButton from "@/components/ui/UiButton.vue";
import UiInput from "@/components/ui/UiInput.vue";
import UiSelect from "@/components/ui/UiSelect.vue";
import { languageName, SUPPORTED_LOCALES, useLocale } from "@/i18n";
import { isAgentHost } from "@/lib/policy";
import { browserZone, timeZones } from "@/lib/schedules";
import { useSetupError } from "./useSetupError";

const props = defineProps<{ setupCode: string; agentHost: string | null; agentPort: number | null }>();
const emit = defineEmits<{ next: []; codeRejected: [] }>();
const { t } = useI18n();
const { locale } = useLocale();
const { error, handle } = useSetupError(() => emit("codeRejected"));

// UTC is always offered: browsers leave it out of their list.
const zones = [...new Set(["UTC", ...timeZones()])].map((z) => ({ value: z, label: z }));
const localZone = browserZone() ?? "UTC";

/** The address in the browser reaches this central; a loopback one means nothing to other nodes. */
function browserHost(): string {
  const host = window.location.hostname.replace(/^\[|\]$/g, "");
  return host === "localhost" || host === "::1" || host.startsWith("127.") ? "" : host;
}

const form = reactive({
  host: props.agentHost ?? browserHost(),
  port: String(props.agentPort ?? 8443),
  timezone: zones.some((z) => z.value === localZone) ? localZone : "UTC",
  language: locale.value as string,
});
const errors = reactive({ host: "", port: "" });
const busy = ref(false);
const languages = SUPPORTED_LOCALES.map((l) => ({ value: l, label: languageName(l) }));

function validate(): boolean {
  const host = form.host.trim();
  if (!host) errors.host = t("errors.required");
  else if (!isAgentHost(host)) errors.host = t("errors.hostFormat");
  else errors.host = "";
  const port = Number(form.port);
  errors.port = /^\d+$/.test(form.port.trim()) && port >= 1 && port <= 65535 ? "" : t("errors.portRange");
  return !errors.host && !errors.port;
}

async function submit() {
  error.value = "";
  if (!validate()) return;
  busy.value = true;
  try {
    await setupApi.saveGlobals(props.setupCode, {
      agent_host: form.host.trim(),
      agent_port: Number(form.port),
      timezone: form.timezone,
      language: form.language as Language,
    });
    emit("next");
  } catch (err) {
    handle(err);
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <form class="space-y-4" novalidate @submit.prevent="submit">
    <p class="text-sm text-foreground-soft">{{ t("setup.globals.intro") }}</p>
    <UiAlert v-if="error" variant="error">{{ error }}</UiAlert>
    <div class="grid gap-4 sm:grid-cols-[1fr_9rem]">
      <UiInput
        v-model="form.host"
        :label="t('setup.globals.agentHost')"
        :hint="t('setup.globals.agentHostHint')"
        :error="errors.host"
        placeholder="central.example.test"
        autocomplete="off"
        spellcheck="false"
        data-testid="globals-host"
      />
      <UiInput
        v-model="form.port"
        :label="t('setup.globals.agentPort')"
        :hint="t('setup.globals.agentPortHint')"
        :error="errors.port"
        inputmode="numeric"
        autocomplete="off"
        data-testid="globals-port"
      />
    </div>
    <UiSelect v-model="form.timezone" :label="t('setup.globals.timezone')" :hint="t('setup.globals.timezoneHint')" :options="zones" />
    <UiSelect
      v-model="form.language"
      :label="t('setup.globals.language')"
      :hint="t('setup.globals.languageHint')"
      :options="languages"
    />
    <UiButton type="submit" :loading="busy">{{ t("setup.globals.submit") }}</UiButton>
  </form>
</template>
