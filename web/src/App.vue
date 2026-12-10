<script setup lang="ts">
import { useI18n } from "vue-i18n";

const { t } = useI18n();
</script>

<template>
  <div class="min-h-screen bg-white text-zinc-900 dark:bg-zinc-950 dark:text-zinc-100">
    <header class="border-b border-zinc-200 px-4 py-3 dark:border-zinc-800">
      <span class="font-semibold">{{ t("app.name") }}</span>
      <span class="ml-2 text-sm opacity-70">{{ t("app.tagline") }}</span>
    </header>
    <main class="p-4">
      <RouterView />
    </main>
  </div>
</template>
