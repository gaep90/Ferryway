<script setup lang="ts">
import { CircleAlert } from "@lucide/vue";
import { computed, onBeforeUnmount, onMounted, ref, useId, watch } from "vue";

defineOptions({ inheritAttrs: false });

const model = defineModel<string>({ required: true });
const props = withDefaults(
  defineProps<{ label: string; hint?: string; error?: string; mono?: boolean; type?: string }>(),
  { hint: "", error: "", mono: false, type: "text" },
);

const id = useId();
const hintId = `${id}-hint`;
const errorId = `${id}-error`;

/** The error speaks of the value that was refused: it goes as soon as the user changes it, and may
 * come back with the next submit or button, also when its text is the same. */
const edited = ref(false);
const shownError = computed(() => (edited.value ? "" : props.error));
watch(
  () => props.error,
  () => (edited.value = false),
);
function checkedAgain(event: Event) {
  if (event.type === "submit" || (event.target instanceof Element && event.target.closest("button"))) edited.value = false;
}
onMounted(() => {
  document.addEventListener("submit", checkedAgain, true);
  document.addEventListener("click", checkedAgain, true);
});
onBeforeUnmount(() => {
  document.removeEventListener("submit", checkedAgain, true);
  document.removeEventListener("click", checkedAgain, true);
});

const describedBy = computed(
  () => [props.hint ? hintId : "", shownError.value ? errorId : ""].filter(Boolean).join(" ") || undefined,
);
</script>

<template>
  <div class="space-y-1">
    <label :for="id" class="block text-sm font-medium">{{ label }}</label>
    <input
      :id="id"
      v-model="model"
      v-bind="$attrs"
      @input="edited = true"
      :type="type"
      :aria-invalid="shownError ? true : undefined"
      :aria-describedby="describedBy"
      :class="[
        'block w-full rounded-lg border bg-card px-3 py-2 text-sm shadow-xs',
        'placeholder:text-muted-foreground',
        shownError ? 'border-danger' : 'border-input',
        mono ? 'font-mono tracking-wider' : '',
      ]"
    />
    <p v-if="hint" :id="hintId" class="text-xs text-muted-foreground">{{ hint }}</p>
    <p v-if="shownError" :id="errorId" class="flex items-start gap-1.5 text-sm text-danger">
      <CircleAlert class="mt-0.5 size-4 shrink-0" aria-hidden="true" />
      <span>{{ shownError }}</span>
    </p>
  </div>
</template>
