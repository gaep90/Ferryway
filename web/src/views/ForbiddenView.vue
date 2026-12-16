<script setup lang="ts">
import { useI18n } from "vue-i18n";
import BrandIllustration from "@/components/BrandIllustration.vue";

// An observer opened a page for administrators only (router guard): say why, and the way back.
const { t } = useI18n();
</script>

<template>
  <section class="space-y-3" data-testid="forbidden">
    <BrandIllustration name="access-denied" class="w-56 sm:w-80" />
    <h1 class="text-2xl font-semibold">{{ t("forbidden.title") }}</h1>
    <p class="max-w-xl text-sm text-muted-foreground">{{ t("forbidden.text") }}</p>
    <RouterLink to="/" class="text-sm text-primary underline underline-offset-2" data-testid="forbidden-home">
      {{ t("forbidden.home") }}
    </RouterLink>
  </section>
</template>
