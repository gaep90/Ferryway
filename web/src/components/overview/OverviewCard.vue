<script setup lang="ts">
import type { Component } from "vue";

/** One card of the Overview: a titled section with an icon, content and an optional footer link. */
const props = defineProps<{ id: string; title: string; icon: Component }>();
</script>

<template>
  <section
    :aria-labelledby="`${props.id}-title`"
    :data-testid="`overview-${props.id}`"
    class="flex min-w-0 flex-col gap-3 rounded-xl border border-border bg-card p-4"
  >
    <h2 :id="`${props.id}-title`" class="flex items-center gap-2 text-base font-semibold">
      <component :is="icon" class="size-5 shrink-0 text-muted-foreground" aria-hidden="true" />
      {{ title }}
    </h2>
    <div class="min-w-0 flex-1 space-y-2 text-sm">
      <slot />
    </div>
    <div v-if="$slots.footer" class="text-sm">
      <slot name="footer" />
    </div>
  </section>
</template>
