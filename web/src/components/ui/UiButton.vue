<script setup lang="ts">
import { LoaderCircle } from "@lucide/vue";
import { computed } from "vue";

const props = withDefaults(
  defineProps<{
    variant?: "primary" | "secondary" | "danger" | "ghost";
    size?: "sm" | "md";
    type?: "button" | "submit";
    loading?: boolean;
    disabled?: boolean;
  }>(),
  { variant: "primary", size: "md", type: "button", loading: false, disabled: false },
);

const variants = {
  primary:
    "bg-teal-700 text-white hover:bg-teal-800 dark:bg-teal-500 dark:text-zinc-950 dark:hover:bg-teal-400 border-transparent",
  secondary:
    "bg-white text-zinc-900 border-zinc-300 hover:bg-zinc-100 dark:bg-zinc-900 dark:text-zinc-100 dark:border-zinc-700 dark:hover:bg-zinc-800",
  danger:
    "bg-red-700 text-white hover:bg-red-800 dark:bg-red-500 dark:text-zinc-950 dark:hover:bg-red-400 border-transparent",
  ghost:
    "bg-transparent text-zinc-700 border-transparent hover:bg-zinc-200/60 dark:text-zinc-300 dark:hover:bg-zinc-800",
};

const classes = computed(() => [
  "inline-flex items-center justify-center gap-2 rounded-lg border font-medium transition-colors",
  "disabled:cursor-not-allowed disabled:opacity-55",
  props.size === "sm" ? "px-2.5 py-1 text-sm" : "px-4 py-2 text-sm",
  variants[props.variant],
]);
</script>

<template>
  <button :type="type" :class="classes" :disabled="disabled || loading" :aria-busy="loading || undefined">
    <LoaderCircle v-if="loading" class="size-4 animate-spin" aria-hidden="true" />
    <slot />
  </button>
</template>
