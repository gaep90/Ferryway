<script setup lang="ts">
import { useI18n } from "vue-i18n";

const { t } = useI18n();
</script>

<template>
  <section class="space-y-3">
    <h1 class="text-2xl font-semibold">{{ t("notFound.title") }}</h1>
    <p class="text-sm text-zinc-600 dark:text-zinc-400">{{ t("notFound.text") }}</p>
    <RouterLink to="/" class="text-sm text-teal-800 underline underline-offset-2 dark:text-teal-300">
      {{ t("notFound.home") }}
    </RouterLink>
  </section>
</template>
