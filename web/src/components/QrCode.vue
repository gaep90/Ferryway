<script setup lang="ts">
import { renderSVG } from "uqr";
import { computed } from "vue";

const props = defineProps<{ value: string; alt: string }>();

// Rendered locally from the otpauth URI: the secret never leaves the browser.
// Shown as a data: image, which the central's Content-Security-Policy allows (img-src data:).
const src = computed(
  () => `data:image/svg+xml;charset=utf-8,${encodeURIComponent(renderSVG(props.value, { ecc: "M", border: 2 }))}`,
);
</script>

<template>
  <img :src="src" :alt="alt" width="192" height="192" data-testid="qr-code" class="size-48 rounded-lg bg-paper p-1 ring-1 ring-border" />
</template>
