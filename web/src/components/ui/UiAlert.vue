<script setup lang="ts">
import { CircleCheck, CircleX, Info, TriangleAlert } from "@lucide/vue";
import { computed } from "vue";

const props = withDefaults(defineProps<{ variant?: "info" | "success" | "warning" | "error"; title?: string }>(), {
  variant: "info",
  title: "",
});

const styles = {
  info: { icon: Info, cls: "border-info-line bg-info-soft text-info-ink" },
  success: { icon: CircleCheck, cls: "border-success-line bg-success-soft text-success-ink" },
  warning: { icon: TriangleAlert, cls: "border-warning-line bg-warning-soft text-warning-ink" },
  error: { icon: CircleX, cls: "border-danger-line bg-danger-soft text-danger-ink" },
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
