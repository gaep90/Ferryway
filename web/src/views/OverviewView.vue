<script setup lang="ts">
import { Ship } from "@lucide/vue";
import { useI18n } from "vue-i18n";

const { t } = useI18n();
</script>

<template>
  <section class="space-y-5">
    <h1 class="text-2xl font-semibold">{{ t("overview.title") }}</h1>
    <div
      class="flex flex-col items-center gap-3 rounded-xl border border-dashed border-input bg-card px-6 py-12 text-center"
    >
      <Ship class="size-10 text-primary" aria-hidden="true" />
      <p class="font-medium">{{ t("overview.empty") }}</p>
      <p class="max-w-md text-sm text-muted-foreground">{{ t("overview.later") }}</p>
    </div>
  </section>
</template>
