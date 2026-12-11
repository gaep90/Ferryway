<script setup lang="ts">
import CopyButton from "./CopyButton.vue";

/** A shell command to paste on a host, with a copy button. */
withDefaults(defineProps<{ command: string; label: string; copyLabel?: string }>(), { copyLabel: "" });
</script>

<template>
  <figure class="space-y-2">
    <figcaption class="text-sm font-medium">{{ label }}</figcaption>
    <pre
      class="max-h-64 overflow-auto rounded-lg border border-border bg-code p-3 font-mono text-xs leading-relaxed break-all whitespace-pre-wrap text-code-foreground"
      data-testid="command-text"
    ><code>{{ command }}</code></pre>
    <CopyButton :text="command" :label="copyLabel" />
  </figure>
</template>
