<script setup lang="ts">
// One action of the migration page that needs a confirmation: what happens (the default slot),
// the typed stack name when the action asks for it, then the step-up code when it asks for
// one (StepUpDialog, with a one-line summary). Without a typed name or step-up it is a plain
// confirmation.
import { ref, watch } from "vue";
import { useI18n } from "vue-i18n";
import StepUpDialog from "@/components/StepUpDialog.vue";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiButton from "@/components/ui/UiButton.vue";
import UiDialog from "@/components/ui/UiDialog.vue";
import UiInput from "@/components/ui/UiInput.vue";
import { errorKey } from "@/lib/errors";

const open = defineModel<boolean>("open", { required: true });
const props = withDefaults(
  defineProps<{
    title: string;
    description: string;
    confirmLabel: string;
    stack: string;
    /** Runs the request; `name` is the typed name, `code` the step-up code when one is asked. */
    action: (name: string, code?: string) => Promise<void>;
    typedName?: boolean;
    stepUp?: boolean;
    stepUpSummary?: string;
    danger?: boolean;
    /** The button that closes the dialog without doing anything ("Cancel" by default). */
    dismissLabel?: string;
    testid?: string;
  }>(),
  { typedName: false, stepUp: false, stepUpSummary: "", danger: false, dismissLabel: "", testid: "migration-action" },
);
const emit = defineEmits<{ done: [] }>();
const { t } = useI18n();

const typed = ref("");
const typedError = ref("");
const error = ref("");
const busy = ref(false);
const stepUpOpen = ref(false);

watch(open, (isOpen) => {
  if (isOpen) {
    typed.value = "";
    typedError.value = "";
    error.value = "";
  }
});

async function submit() {
  error.value = "";
  if (props.typedName && typed.value.trim() !== props.stack) {
    typedError.value = t("migration.typedMismatch", { stack: props.stack });
    return;
  }
  typedError.value = "";
  if (props.stepUp) {
    open.value = false;
    stepUpOpen.value = true;
    return;
  }
  busy.value = true;
  try {
    await props.action(typed.value.trim());
    open.value = false;
    emit("done");
  } catch (err) {
    error.value = t(errorKey(err, "migration"));
  } finally {
    busy.value = false;
  }
}

const withCode = (code: string) => props.action(typed.value.trim(), code);
</script>

<template>
  <UiDialog v-model:open="open" :title="title" :description="description" wide>
    <form class="space-y-4" novalidate :data-testid="testid" @submit.prevent="submit">
      <div class="space-y-2 text-sm">
        <slot />
      </div>
      <UiAlert v-if="error" variant="error" :data-testid="`${testid}-error`">{{ error }}</UiAlert>
      <UiInput
        v-if="typedName"
        v-model="typed"
        :label="t('migration.typedLabel', { stack })"
        :error="typedError"
        autocomplete="off"
        spellcheck="false"
        :data-testid="`${testid}-name`"
      />
      <p v-if="stepUp" class="text-xs text-muted-foreground">{{ t("migration.codeNext") }}</p>
      <div class="flex flex-col-reverse gap-2 sm:flex-row sm:justify-end">
        <UiButton variant="secondary" @click="open = false">{{ dismissLabel || t("common.cancel") }}</UiButton>
        <UiButton type="submit" :variant="danger ? 'danger' : 'primary'" :loading="busy" :data-testid="`${testid}-submit`">
          {{ confirmLabel }}
        </UiButton>
      </div>
    </form>
  </UiDialog>
  <StepUpDialog
    v-if="stepUp"
    v-model:open="stepUpOpen"
    :summary="stepUpSummary"
    :action="withCode"
    :danger="danger"
    error-context="migration"
    @done="emit('done')"
  />
</template>
