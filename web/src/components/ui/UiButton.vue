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
  primary: "bg-primary text-primary-foreground hover:bg-primary-hover border-transparent",
  secondary: "bg-card text-foreground border-input hover:bg-accent",
  danger: "bg-danger text-danger-foreground hover:bg-danger-hover border-transparent",
  ghost: "bg-transparent text-foreground-soft border-transparent hover:bg-accent",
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
