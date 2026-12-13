<script setup lang="ts">
import { CircleCheck } from "@lucide/vue";

/** The empty state of an Overview card: says what is fine, with an icon (not only colour). */
</script>

<template>
  <p class="flex items-start gap-2 text-success-ink" data-testid="overview-fine">
    <CircleCheck class="mt-0.5 size-4 shrink-0" aria-hidden="true" />
    <span><slot /></span>
  </p>
</template>
