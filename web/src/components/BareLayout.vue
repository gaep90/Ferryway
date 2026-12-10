<script setup lang="ts">
import { useI18n } from "vue-i18n";
import BrandMark from "./BrandMark.vue";
import LanguageSwitcher from "./LanguageSwitcher.vue";
import ThemeToggle from "./ThemeToggle.vue";

withDefaults(defineProps<{ wide?: boolean }>(), { wide: false });
const { t } = useI18n();
</script>

<template>
  <div class="flex min-h-screen flex-col">
    <header class="flex items-center justify-between gap-3 px-4 py-3 sm:px-6">
      <div class="flex items-center gap-2">
        <BrandMark />
        <span class="text-lg font-semibold">{{ t("app.name") }}</span>
      </div>
      <div class="flex items-center gap-2">
        <LanguageSwitcher />
        <ThemeToggle />
      </div>
    </header>
    <main id="main" :class="['mx-auto w-full flex-1 px-4 pt-4 pb-12 sm:pt-10', wide ? 'max-w-3xl' : 'max-w-md']">
      <slot />
    </main>
  </div>
</template>
