<script setup lang="ts">
import { ref } from "vue";
import { useI18n } from "vue-i18n";
import { setupApi } from "@/api/endpoints";
import type { SetupAdminResponse } from "@/api/types";
import CodeField from "@/components/CodeField.vue";
import TotpEnrolment from "@/components/TotpEnrolment.vue";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiButton from "@/components/ui/UiButton.vue";
import { cleanCode, isTotp } from "@/lib/otp";
import { useSetupError } from "./useSetupError";

const props = defineProps<{ setupCode: string; enrol: SetupAdminResponse | null }>();
const emit = defineEmits<{ next: [codes: string[]]; codeRejected: []; recreate: [] }>();
const { t } = useI18n();
const { error, handle } = useSetupError(() => emit("codeRejected"));

const code = ref("");
const codeError = ref("");
const busy = ref(false);

async function submit() {
  error.value = "";
  if (!isTotp(code.value)) {
    codeError.value = t("errors.codeFormat");
    return;
  }
  codeError.value = "";
  busy.value = true;
  try {
    const res = await setupApi.confirmTotp(props.setupCode, cleanCode(code.value));
    emit("next", res.recovery_codes);
  } catch (err) {
    code.value = "";
    handle(err, { 400: "errors.codeRejected", 422: "errors.codeRejected" });
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <div class="space-y-5">
    <p class="text-sm text-zinc-700 dark:text-zinc-300">{{ t("setup.totp.intro") }}</p>
    <TotpEnrolment v-if="enrol" :otpauth="enrol.otpauth" :secret="enrol.secret" />
    <template v-else>
      <UiAlert variant="warning" :title="t('setup.totp.resumedTitle')">{{ t("setup.totp.resumed") }}</UiAlert>
      <UiButton variant="secondary" data-testid="totp-recreate" @click="emit('recreate')">{{ t("setup.totp.recreate") }}</UiButton>
    </template>
    <form class="space-y-4" novalidate @submit.prevent="submit">
      <UiAlert v-if="error" variant="error">{{ error }}</UiAlert>
      <CodeField v-model="code" :label="t('enrol.codeLabel')" :error="codeError" />
      <UiButton type="submit" :loading="busy">{{ t("setup.totp.submit") }}</UiButton>
    </form>
  </div>
</template>
