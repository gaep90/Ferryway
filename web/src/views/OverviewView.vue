<script setup lang="ts">
import { Ship } from "@lucide/vue";
import { useI18n } from "vue-i18n";

const { t } = useI18n();
</script>

<template>
  <section class="space-y-5">
    <h1 class="text-2xl font-semibold">{{ t("overview.title") }}</h1>
    <div
      class="flex flex-col items-center gap-3 rounded-xl border border-dashed border-zinc-300 bg-white px-6 py-12 text-center dark:border-zinc-700 dark:bg-zinc-900"
    >
      <Ship class="size-10 text-teal-700 dark:text-teal-400" aria-hidden="true" />
      <p class="font-medium">{{ t("overview.empty") }}</p>
      <p class="max-w-md text-sm text-zinc-600 dark:text-zinc-400">{{ t("overview.later") }}</p>
    </div>
  </section>
</template>
