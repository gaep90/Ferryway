<script setup lang="ts">
import type { IllustrationName } from "@/lib/illustrations";
import BrandIllustration from "./BrandIllustration.vue";

// An empty list: the kit's illustration above the message (the slot). `small` inside a card.
withDefaults(defineProps<{ name: IllustrationName; small?: boolean }>(), { small: false });
</script>

<template>
  <div class="flex flex-col items-center gap-2 py-4 text-center">
    <BrandIllustration :name="name" :class="small ? 'w-32 sm:w-40' : 'w-40 sm:w-56'" />
    <slot />
  </div>
</template>
