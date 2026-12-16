<script setup lang="ts">
// The images the migration copies from the old node (row `images.copy`): reference, size and
// the services that use each. The row's accept tick is the "copy these images" decision.
import { useI18n } from "vue-i18n";
import { useLocale } from "@/i18n";
import { formatBytes } from "@/lib/destinations";
import type { ImageItem } from "@/lib/migrations";

defineProps<{ items: ImageItem[] }>();
const { t } = useI18n();
const { locale } = useLocale();
</script>

<template>
  <ul class="space-y-1" data-testid="local-images">
    <li v-for="img in items" :key="img.reference" class="flex flex-wrap items-baseline gap-x-2">
      <span class="font-mono break-all">{{ img.reference }}</span>
      <span v-if="img.size !== null" class="text-muted-foreground">{{ formatBytes(img.size, locale) }}</span>
      <span v-if="img.services.length" class="text-muted-foreground">{{ t("migration.imageServices", { services: img.services.join(", ") }) }}</span>
    </li>
  </ul>
</template>
