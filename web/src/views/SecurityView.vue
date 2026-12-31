<script setup lang="ts">
import { reactive, ref } from "vue";
import { useI18n } from "vue-i18n";
import { authApi } from "@/api/endpoints";
import OidcLink from "@/components/settings/OidcLink.vue";
import StepUpDialog from "@/components/StepUpDialog.vue";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiButton from "@/components/ui/UiButton.vue";
import UiInput from "@/components/ui/UiInput.vue";
import { MIN_PASSWORD_LENGTH } from "@/lib/policy";
import { useAuthStore } from "@/stores/auth";

/** How the signed-in user gets in: password and single sign-on. */
const { t } = useI18n();
const auth = useAuthStore();

// Password
const pw = reactive({ current: "", next: "", confirm: "" });
const pwErrors = reactive({ current: "", next: "", confirm: "" });
const pwDone = ref(false);
const stepUpOpen = ref(false);

function submitPassword() {
  pwDone.value = false;
  pwErrors.current = pw.current ? "" : t("errors.required");
  pwErrors.next = pw.next.length >= MIN_PASSWORD_LENGTH ? "" : t("errors.passwordTooShort", { min: MIN_PASSWORD_LENGTH });
  pwErrors.confirm = pw.confirm === pw.next ? "" : t("errors.passwordMismatch");
  if (pwErrors.current || pwErrors.next || pwErrors.confirm) return;
  stepUpOpen.value = true;
}

async function changePassword(code: string) {
  await authApi.changePassword(pw.current, pw.next, code);
}

function onPasswordChanged() {
  Object.assign(pw, { current: "", next: "", confirm: "" });
  pwDone.value = true;
}
</script>

<template>
  <section class="max-w-3xl space-y-6">
    <div>
      <h1 class="text-2xl font-semibold">{{ t("security.title") }}</h1>
      <p class="mt-1 text-sm text-muted-foreground">{{ t("security.intro") }}</p>
    </div>

    <section
      v-if="auth.user?.has_password !== false"
      class="space-y-4 rounded-xl border border-border bg-card p-5"
      aria-labelledby="pw-title"
    >
      <div>
        <h2 id="pw-title" class="text-lg font-semibold">{{ t("settings.password.title") }}</h2>
        <p class="mt-1 text-sm text-muted-foreground">{{ t("settings.password.intro") }}</p>
      </div>
      <UiAlert v-if="pwDone" variant="success">{{ t("settings.password.done") }}</UiAlert>
      <form class="space-y-4" novalidate @submit.prevent="submitPassword">
        <UiInput
          v-model="pw.current"
          type="password"
          :label="t('settings.password.current')"
          :error="pwErrors.current"
          autocomplete="current-password"
        />
        <UiInput
          v-model="pw.next"
          type="password"
          :label="t('settings.password.new')"
          :hint="t('passwordPolicy', { min: MIN_PASSWORD_LENGTH })"
          :error="pwErrors.next"
          autocomplete="new-password"
        />
        <UiInput
          v-model="pw.confirm"
          type="password"
          :label="t('settings.password.confirm')"
          :error="pwErrors.confirm"
          autocomplete="new-password"
        />
        <UiButton type="submit">{{ t("settings.password.submit") }}</UiButton>
      </form>
    </section>

    <OidcLink />

    <StepUpDialog
      v-model:open="stepUpOpen"
      :summary="t('settings.password.summary')"
      :action="changePassword"
      :confirm-label="t('settings.password.submit')"
      @done="onPasswordChanged"
    />
  </section>
</template>
