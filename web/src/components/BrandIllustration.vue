<script setup lang="ts">
import { computed } from "vue";
import { illustrationSize, illustrationUrl, type IllustrationName } from "@/lib/illustrations";
import { effectiveTheme } from "@/lib/theme";

// Decorative: the text next to it says everything, so screen readers skip it. Size and the
// breakpoints where it shows are set by the caller's classes (it scales to its width).
// `fill` covers the whole box it sits in (the sign-in side panel), cropping from the right.
const props = defineProps<{ name: IllustrationName; fill?: boolean }>();
const size = computed(() => illustrationSize(props.name));
const src = computed(() => illustrationUrl(props.name, effectiveTheme.value));
</script>

<template>
  <img
    :src="src"
    :width="size.width"
    :height="size.height"
    alt=""
    aria-hidden="true"
    decoding="async"
    :class="[
      'pointer-events-none select-none',
      fill ? 'absolute inset-0 h-full w-full object-cover object-left' : 'h-auto max-w-full',
    ]"
    :data-illustration="name"
  />
</template>
