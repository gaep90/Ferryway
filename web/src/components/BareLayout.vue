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
  <div class="relative flex min-h-screen">
    <div class="flex min-h-screen min-w-0 flex-1 flex-col">
      <header
        :class="[
          'flex items-center justify-between gap-3 px-4 py-3 sm:px-6',
          slots.aside ? 'lg:absolute lg:inset-x-0 lg:top-0 lg:z-10' : '',
        ]"
      >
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
          slots.aside ? 'max-w-md lg:flex lg:flex-col lg:justify-center lg:pt-20' : wide ? 'max-w-3xl' : 'max-w-md',
        ]"
      >
        <slot />
      </main>
    </div>
    <!-- Large screens: the picture fills the right side from top to bottom and fades into the
         page on its left edge, so page and picture read as one. -->
    <div v-if="slots.aside" class="relative hidden overflow-hidden lg:block lg:w-[46%]" data-testid="bare-aside">
      <slot name="aside" />
      <div class="pointer-events-none absolute inset-y-0 left-0 w-48 bg-linear-to-r from-background via-background/70 via-30% to-transparent" aria-hidden="true" />
    </div>
  </div>
</template>
