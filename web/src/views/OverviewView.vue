<script setup lang="ts">
import { useI18n } from "vue-i18n";

const { t } = useI18n();
</script>

<template>
  <section>
    <h1 class="text-2xl font-semibold">{{ t("overview.title") }}</h1>
    <p class="mt-2 text-sm opacity-80">{{ t("overview.empty") }}</p>
  </section>
</template>
