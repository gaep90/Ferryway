<script setup lang="ts">
import { reactive, ref } from "vue";
import { useI18n } from "vue-i18n";
import { setupApi } from "@/api/endpoints";
import type { SetupAdminResponse } from "@/api/types";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiButton from "@/components/ui/UiButton.vue";
import UiInput from "@/components/ui/UiInput.vue";
import { isUsername, MIN_PASSWORD_LENGTH } from "@/lib/policy";
import { useSetupError } from "./useSetupError";

const props = defineProps<{ setupCode: string }>();
const emit = defineEmits<{ next: [enrol: SetupAdminResponse]; codeRejected: [] }>();
const { t } = useI18n();
const { error, handle } = useSetupError(() => emit("codeRejected"));

const form = reactive({ username: "", password: "", confirm: "" });
const errors = reactive({ username: "", password: "", confirm: "" });
const busy = ref(false);

function validate(): boolean {
  const username = form.username.trim();
  errors.username = !username ? t("errors.required") : isUsername(username) ? "" : t("errors.usernameFormat");
  errors.password = form.password.length >= MIN_PASSWORD_LENGTH ? "" : t("errors.passwordTooShort", { min: MIN_PASSWORD_LENGTH });
  errors.confirm = form.confirm === form.password ? "" : t("errors.passwordMismatch");
  return !errors.username && !errors.password && !errors.confirm;
}

async function submit() {
  error.value = "";
  if (!validate()) return;
  busy.value = true;
  try {
    const enrol = await setupApi.createAdmin(props.setupCode, form.username.trim(), form.password);
    form.password = "";
    form.confirm = "";
    emit("next", enrol);
  } catch (err) {
    handle(err);
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <form class="space-y-4" novalidate @submit.prevent="submit">
    <p class="text-sm text-zinc-700 dark:text-zinc-300">{{ t("setup.admin.intro") }}</p>
    <UiAlert v-if="error" variant="error">{{ error }}</UiAlert>
    <UiInput
      v-model="form.username"
      :label="t('setup.admin.username')"
      :hint="t('setup.admin.usernameHint')"
      :error="errors.username"
      autocomplete="username"
      data-testid="admin-username"
    />
    <UiInput
      v-model="form.password"
      type="password"
      :label="t('setup.admin.password')"
      :hint="t('passwordPolicy', { min: MIN_PASSWORD_LENGTH })"
      :error="errors.password"
      autocomplete="new-password"
      data-testid="admin-password"
    />
    <UiInput
      v-model="form.confirm"
      type="password"
      :label="t('setup.admin.confirm')"
      :error="errors.confirm"
      autocomplete="new-password"
      data-testid="admin-confirm"
    />
    <UiButton type="submit" :loading="busy">{{ t("setup.admin.submit") }}</UiButton>
  </form>
</template>
