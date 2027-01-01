<script setup lang="ts">
import { LoaderCircle } from "@lucide/vue";
import type { Component } from "vue";

withDefaults(defineProps<{ tone?: "neutral" | "success" | "warning" | "danger" | "info"; icon?: Component }>(), {
  tone: "neutral",
  icon: undefined,
});

const tones = {
  neutral: "bg-muted text-foreground-soft ring-border",
  success: "bg-success-soft text-success-ink ring-success-line",
  warning: "bg-warning-soft text-warning-ink ring-warning-line",
  danger: "bg-danger-soft text-danger-ink ring-danger-line",
  info: "bg-info-soft text-info-ink ring-info-line",
};
</script>

<template>
  <span :class="['inline-flex items-center gap-1 whitespace-nowrap rounded-full px-2 py-0.5 text-xs font-medium ring-1 ring-inset', tones[tone]]">
    <component
      :is="icon"
      v-if="icon"
      :class="['size-3.5', icon === LoaderCircle ? 'animate-spin motion-reduce:animate-none' : '']"
      aria-hidden="true"
    />
    <slot />
  </span>
</template>
