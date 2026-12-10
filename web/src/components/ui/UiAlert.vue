<script setup lang="ts">
import { CircleCheck, CircleX, Info, TriangleAlert } from "@lucide/vue";
import { computed } from "vue";

const props = withDefaults(defineProps<{ variant?: "info" | "success" | "warning" | "error"; title?: string }>(), {
  variant: "info",
  title: "",
});

const styles = {
  info: { icon: Info, cls: "border-sky-300 bg-sky-50 text-sky-950 dark:border-sky-800 dark:bg-sky-950/40 dark:text-sky-100" },
  success: {
    icon: CircleCheck,
    cls: "border-emerald-300 bg-emerald-50 text-emerald-950 dark:border-emerald-800 dark:bg-emerald-950/40 dark:text-emerald-100",
  },
  warning: {
    icon: TriangleAlert,
    cls: "border-amber-300 bg-amber-50 text-amber-950 dark:border-amber-700 dark:bg-amber-950/40 dark:text-amber-100",
  },
  error: { icon: CircleX, cls: "border-red-300 bg-red-50 text-red-950 dark:border-red-800 dark:bg-red-950/40 dark:text-red-100" },
};
const style = computed(() => styles[props.variant]);
</script>

<template>
  <div
    :role="variant === 'error' ? 'alert' : 'status'"
    :class="['flex gap-3 rounded-lg border px-4 py-3 text-sm', style.cls]"
    :data-variant="variant"
  >
    <component :is="style.icon" class="mt-0.5 size-5 shrink-0" aria-hidden="true" />
    <div class="space-y-1">
      <p v-if="title" class="font-semibold">{{ title }}</p>
      <div><slot /></div>
    </div>
  </div>
</template>
