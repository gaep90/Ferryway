<script setup lang="ts">
import { ShieldCheck } from "@lucide/vue";
import { ref, watch } from "vue";
import { useI18n } from "vue-i18n";
import { ApiError, StepUpError } from "@/api/client";
import { errorKey, type ErrorContext } from "@/lib/errors";
import { cleanCode, isTotp } from "@/lib/otp";
import CodeField from "./CodeField.vue";
import UiAlert from "./ui/UiAlert.vue";
import UiButton from "./ui/UiButton.vue";
import UiDialog from "./ui/UiDialog.vue";

const open = defineModel<boolean>("open", { required: true });
const props = withDefaults(
  defineProps<{
    /** What will happen, in plain words. */
    summary: string;
    /** Runs the sensitive request with the fresh code. */
    action: (code: string) => Promise<void>;
    confirmLabel?: string;
    danger?: boolean;
    errorContext?: ErrorContext;
  }>(),
  { confirmLabel: "", danger: false, errorContext: "generic" },
);
const emit = defineEmits<{ done: [] }>();
const { t } = useI18n();

const code = ref("");
const codeError = ref("");
const actionError = ref("");
const busy = ref(false);

watch(open, (isOpen) => {
  // The code is single-use and never kept after the dialog closes.
  code.value = "";
  codeError.value = "";
  actionError.value = "";
  if (!isOpen) busy.value = false;
});

async function submit() {
  actionError.value = "";
  if (!isTotp(code.value)) {
    codeError.value = t("errors.codeFormat");
    return;
  }
  codeError.value = "";
  busy.value = true;
  try {
    await props.action(cleanCode(code.value));
    open.value = false;
    emit("done");
  } catch (err) {
    code.value = "";
    if (err instanceof StepUpError) codeError.value = t(errorKey(err));
    else if (err instanceof ApiError && err.status === 401) open.value = false;
    else actionError.value = t(errorKey(err, props.errorContext));
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <UiDialog v-model:open="open" :title="t('stepUp.title')" :description="t('stepUp.intro')">
    <form class="space-y-4" novalidate @submit.prevent="submit">
      <div
        class="flex items-start gap-2 rounded-lg border border-zinc-200 bg-zinc-50 p-3 text-sm dark:border-zinc-700 dark:bg-zinc-800/60"
      >
        <ShieldCheck class="mt-0.5 size-4 shrink-0 text-teal-700 dark:text-teal-400" aria-hidden="true" />
        <span data-testid="stepup-summary">{{ summary }}</span>
      </div>
      <UiAlert v-if="actionError" variant="error">{{ actionError }}</UiAlert>
      <CodeField v-model="code" :label="t('stepUp.codeLabel')" :error="codeError" />
      <div class="flex flex-wrap justify-end gap-2">
        <UiButton variant="secondary" @click="open = false">{{ t("common.cancel") }}</UiButton>
        <UiButton type="submit" :variant="danger ? 'danger' : 'primary'" :loading="busy" data-testid="stepup-submit">
          {{ confirmLabel || t("stepUp.submit") }}
        </UiButton>
      </div>
    </form>
  </UiDialog>
</template>
