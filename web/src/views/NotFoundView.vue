<script setup lang="ts">
import { useI18n } from "vue-i18n";
import BrandIllustration from "@/components/BrandIllustration.vue";

const { t } = useI18n();
</script>

<template>
  <section class="space-y-3">
    <BrandIllustration name="not-found" class="w-56 sm:w-80" />
    <h1 class="text-2xl font-semibold">{{ t("notFound.title") }}</h1>
    <p class="text-sm text-muted-foreground">{{ t("notFound.text") }}</p>
    <RouterLink to="/" class="text-sm text-primary underline underline-offset-2">
      {{ t("notFound.home") }}
    </RouterLink>
  </section>
</template>
