<script setup lang="ts">
import { computed } from "vue";
import { illustrationSize, illustrationUrl, type IllustrationName } from "@/lib/illustrations";
import { effectiveTheme } from "@/lib/theme";

// Decorative: the text next to it says everything, so screen readers skip it. Size and the
// breakpoints where it shows are set by the caller's classes (it scales to its width).
const props = defineProps<{ name: IllustrationName }>();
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
    class="pointer-events-none h-auto max-w-full select-none"
    :data-illustration="name"
  />
</template>
