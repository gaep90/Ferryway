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
    /** "code": asks a fresh code (deletions, secrets, access, migrations). "confirm": asks only to
     * confirm. "run": nothing to ask, the request starts at once; the dialog shows its progress
     * and, if it fails, why (owner decision of 30 Dec: no code to add or change settings). */
    mode?: "code" | "confirm" | "run";
  }>(),
  { confirmLabel: "", danger: false, errorContext: "generic", mode: "code" },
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
  else if (props.mode === "run") void submit();
});

async function submit() {
  actionError.value = "";
  if (props.mode === "code" && !isTotp(code.value)) {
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
    if (err instanceof StepUpError && props.mode === "code") codeError.value = t(errorKey(err));
    else if (err instanceof ApiError && err.status === 401) open.value = false;
    else actionError.value = t(errorKey(err, props.errorContext));
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <UiDialog v-model:open="open" :title="mode === 'code' ? t('stepUp.title') : confirmLabel || t('stepUp.submit')" :description="mode === 'code' ? t('stepUp.intro') : ''">
    <form class="space-y-4" novalidate @submit.prevent="submit">
      <div
        class="flex items-start gap-2 rounded-lg border border-border bg-muted p-3 text-sm"
      >
        <ShieldCheck class="mt-0.5 size-4 shrink-0 text-primary" aria-hidden="true" />
        <span class="whitespace-pre-line" data-testid="stepup-summary">{{ summary }}</span>
      </div>
      <UiAlert v-if="actionError" variant="error">{{ actionError }}</UiAlert>
      <CodeField v-if="mode === 'code'" v-model="code" :label="t('stepUp.codeLabel')" :error="codeError" />
      <div class="flex flex-wrap justify-end gap-2">
        <UiButton variant="secondary" @click="open = false">{{ t("common.cancel") }}</UiButton>
        <UiButton type="submit" :variant="danger ? 'danger' : 'primary'" :loading="busy" data-testid="stepup-submit">
          {{ mode === "run" && actionError ? t("common.retry") : confirmLabel || t("stepUp.submit") }}
        </UiButton>
      </div>
    </form>
  </UiDialog>
</template>
