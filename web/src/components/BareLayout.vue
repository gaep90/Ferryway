<script setup lang="ts">
import { useSlots } from "vue";
import BrandMark from "./BrandMark.vue";
import LanguageSwitcher from "./LanguageSwitcher.vue";
import ThemeToggle from "./ThemeToggle.vue";

withDefaults(defineProps<{ wide?: boolean }>(), { wide: false });
// An `aside` (the sign-in illustration) sits next to the content on large screens only.
const slots = useSlots();
</script>

<template>
  <div class="flex min-h-screen flex-col">
    <header class="flex items-center justify-between gap-3 px-4 py-3 sm:px-6">
      <BrandMark />
      <div class="flex items-center gap-2">
        <LanguageSwitcher />
        <ThemeToggle />
      </div>
    </header>
    <main
      id="main"
      :class="[
        'mx-auto w-full flex-1 px-4 pt-4 pb-12 sm:pt-10',
        slots.aside ? 'max-w-md lg:grid lg:max-w-5xl lg:grid-cols-[28rem_1fr] lg:items-center lg:gap-12' : wide ? 'max-w-3xl' : 'max-w-md',
      ]"
    >
      <div v-if="slots.aside" class="min-w-0">
        <slot />
      </div>
      <slot v-else />
      <div v-if="slots.aside" class="hidden lg:flex lg:justify-center">
        <slot name="aside" />
      </div>
    </main>
  </div>
</template>
