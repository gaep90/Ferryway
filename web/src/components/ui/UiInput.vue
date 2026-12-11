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
        'block w-full rounded-lg border bg-card px-3 py-2 text-sm shadow-xs',
        'placeholder:text-muted-foreground',
        error ? 'border-danger' : 'border-input',
        mono ? 'font-mono tracking-wider' : '',
      ]"
    />
    <p v-if="hint" :id="hintId" class="text-xs text-muted-foreground">{{ hint }}</p>
    <p v-if="error" :id="errorId" class="flex items-start gap-1.5 text-sm text-danger">
      <CircleAlert class="mt-0.5 size-4 shrink-0" aria-hidden="true" />
      <span>{{ error }}</span>
    </p>
  </div>
</template>
