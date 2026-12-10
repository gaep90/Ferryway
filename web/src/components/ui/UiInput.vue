<script setup lang="ts">
import { CircleAlert } from "@lucide/vue";
import { computed, useId } from "vue";

defineOptions({ inheritAttrs: false });

const model = defineModel<string>({ required: true });
const props = withDefaults(
  defineProps<{ label: string; hint?: string; error?: string; mono?: boolean; type?: string }>(),
  { hint: "", error: "", mono: false, type: "text" },
);

const id = useId();
const hintId = `${id}-hint`;
const errorId = `${id}-error`;
const describedBy = computed(
  () => [props.hint ? hintId : "", props.error ? errorId : ""].filter(Boolean).join(" ") || undefined,
);
</script>

<template>
  <div class="space-y-1">
    <label :for="id" class="block text-sm font-medium">{{ label }}</label>
    <input
      :id="id"
      v-model="model"
      v-bind="$attrs"
      :type="type"
      :aria-invalid="error ? true : undefined"
      :aria-describedby="describedBy"
      :class="[
        'block w-full rounded-lg border bg-white px-3 py-2 text-sm shadow-xs dark:bg-zinc-900',
        'placeholder:text-zinc-400 dark:placeholder:text-zinc-500',
        error ? 'border-red-600 dark:border-red-400' : 'border-zinc-300 dark:border-zinc-700',
        mono ? 'font-mono tracking-wider' : '',
      ]"
    />
    <p v-if="hint" :id="hintId" class="text-xs text-zinc-600 dark:text-zinc-400">{{ hint }}</p>
    <p v-if="error" :id="errorId" class="flex items-start gap-1.5 text-sm text-red-700 dark:text-red-400">
      <CircleAlert class="mt-0.5 size-4 shrink-0" aria-hidden="true" />
      <span>{{ error }}</span>
    </p>
  </div>
</template>
