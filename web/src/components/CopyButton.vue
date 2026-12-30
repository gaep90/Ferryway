<script setup lang="ts">
import { Check, Copy, TriangleAlert } from "@lucide/vue";
import { ref } from "vue";
import { useI18n } from "vue-i18n";
import UiButton from "./ui/UiButton.vue";

const props = withDefaults(defineProps<{ text: string; label?: string }>(), { label: "" });
const { t } = useI18n();
const state = ref<"idle" | "copied" | "failed">("idle");
const root = ref<HTMLElement | null>(null);
let timer: ReturnType<typeof setTimeout> | undefined;

/** Over plain HTTP the page has no clipboard API: the older command copies what is selected in a
 * field. The field is put beside the button, so it can take the focus inside a dialog too. */
function copySelected(): boolean {
  const before = document.activeElement;
  const field = document.createElement("textarea");
  field.value = props.text;
  field.readOnly = true;
  field.setAttribute("aria-hidden", "true");
  field.className = "fixed top-0 left-0 size-px opacity-0";
  (root.value ?? document.body).appendChild(field);
  try {
    field.focus({ preventScroll: true });
    field.select();
    return document.execCommand("copy");
  } finally {
    field.value = "";
    field.remove();
    if (before instanceof HTMLElement) before.focus({ preventScroll: true });
  }
}

async function copy() {
  try {
    if (navigator.clipboard) await navigator.clipboard.writeText(props.text);
    else if (!copySelected()) throw new Error("copy refused");
    state.value = "copied";
  } catch {
    state.value = "failed";
  }
  clearTimeout(timer);
  timer = setTimeout(() => (state.value = "idle"), 4000);
}
</script>

<template>
  <div ref="root" class="inline-flex flex-col items-start gap-1">
    <UiButton variant="secondary" size="sm" @click="copy">
      <Check v-if="state === 'copied'" class="size-4" aria-hidden="true" />
      <Copy v-else class="size-4" aria-hidden="true" />
      {{ state === "copied" ? t("common.copied") : label || t("common.copy") }}
    </UiButton>
    <p v-if="state === 'failed'" role="alert" class="flex items-start gap-1 text-xs text-danger">
      <TriangleAlert class="mt-0.5 size-3.5 shrink-0" aria-hidden="true" />
      {{ t("errors.copyFailed") }}
    </p>
  </div>
</template>
