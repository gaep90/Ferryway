<script setup lang="ts">
import { ref, watch } from "vue";
import { useI18n } from "vue-i18n";
import UiButton from "../ui/UiButton.vue";
import UiDialog from "../ui/UiDialog.vue";
import UiInput from "../ui/UiInput.vue";

/** Asks the user to type the exact name of the item before a destructive action. */
const open = defineModel<boolean>("open", { required: true });
const props = withDefaults(
  defineProps<{
    title: string;
    description: string;
    name: string;
    confirmLabel: string;
    /** Field label and mismatch text; the node wording is the default. */
    typedLabel?: string;
    mismatchText?: string;
  }>(),
  { typedLabel: "", mismatchText: "" },
);
const emit = defineEmits<{ confirm: [typed: string] }>();
const { t } = useI18n();

const typed = ref("");
const error = ref("");

watch(open, () => {
  typed.value = "";
  error.value = "";
});

function submit() {
  if (typed.value.trim() !== props.name) {
    error.value = props.mismatchText || t("nodes.typed.mismatch", { name: props.name });
    return;
  }
  const value = typed.value.trim();
  open.value = false;
  emit("confirm", value);
}
</script>

<template>
  <UiDialog v-model:open="open" :title="title" :description="description">
    <form class="space-y-4" novalidate @submit.prevent="submit">
      <slot />
      <UiInput
        v-model="typed"
        :label="typedLabel || t('nodes.typed.label', { name })"
        :error="error"
        autocomplete="off"
        spellcheck="false"
        data-testid="typed-name"
      />
      <div class="flex flex-wrap justify-end gap-2">
        <UiButton variant="secondary" @click="open = false">{{ t("common.cancel") }}</UiButton>
        <UiButton type="submit" variant="danger" data-testid="typed-submit">
          {{ confirmLabel }}
        </UiButton>
      </div>
    </form>
  </UiDialog>
</template>
