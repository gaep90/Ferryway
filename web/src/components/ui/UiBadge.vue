<script setup lang="ts">
import type { Component } from "vue";

withDefaults(defineProps<{ tone?: "neutral" | "success" | "warning" | "danger" | "info"; icon?: Component }>(), {
  tone: "neutral",
  icon: undefined,
});

const tones = {
  neutral: "bg-zinc-100 text-zinc-800 ring-zinc-300 dark:bg-zinc-800 dark:text-zinc-200 dark:ring-zinc-700",
  success: "bg-emerald-50 text-emerald-900 ring-emerald-300 dark:bg-emerald-950/50 dark:text-emerald-200 dark:ring-emerald-800",
  warning: "bg-amber-50 text-amber-900 ring-amber-300 dark:bg-amber-950/50 dark:text-amber-200 dark:ring-amber-800",
  danger: "bg-red-50 text-red-900 ring-red-300 dark:bg-red-950/50 dark:text-red-200 dark:ring-red-800",
  info: "bg-sky-50 text-sky-900 ring-sky-300 dark:bg-sky-950/50 dark:text-sky-200 dark:ring-sky-800",
};
</script>

<template>
  <span :class="['inline-flex items-center gap-1 whitespace-nowrap rounded-full px-2 py-0.5 text-xs font-medium ring-1 ring-inset', tones[tone]]">
    <component :is="icon" v-if="icon" class="size-3.5" aria-hidden="true" />
    <slot />
  </span>
</template>
