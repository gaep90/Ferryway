<script setup lang="ts">
import { computed, useId } from "vue";

defineOptions({ inheritAttrs: false });

const model = defineModel<string>({ required: true });
const props = withDefaults(
  defineProps<{ label: string; options: { value: string; label: string }[]; hint?: string }>(),
  { hint: "" },
);

const id = useId();
const hintId = `${id}-hint`;
const describedBy = computed(() => (props.hint ? hintId : undefined));
</script>

<template>
  <div class="space-y-1">
    <label :for="id" class="block text-sm font-medium">{{ label }}</label>
    <select
      :id="id"
      v-model="model"
      v-bind="$attrs"
      :aria-describedby="describedBy"
      class="block w-full rounded-lg border border-input bg-card px-3 py-2 text-sm"
    >
      <option v-for="o in options" :key="o.value" :value="o.value">{{ o.label }}</option>
    </select>
    <p v-if="hint" :id="hintId" class="text-xs text-muted-foreground">{{ hint }}</p>
  </div>
</template>
