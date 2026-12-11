<script setup lang="ts">
import { Languages } from "@lucide/vue";
import { useI18n } from "vue-i18n";
import { isLocale, languageName, SUPPORTED_LOCALES, useLocale } from "@/i18n";

const { t } = useI18n();
const { locale, setLocale } = useLocale();

function onChange(event: Event) {
  const value = (event.target as HTMLSelectElement).value;
  if (isLocale(value)) setLocale(value);
}
</script>

<template>
  <label class="inline-flex items-center gap-1.5 text-sm text-foreground-soft">
    <Languages class="size-4" aria-hidden="true" />
    <span class="sr-only">{{ t("language.label") }}</span>
    <select
      :value="locale"
      class="rounded-md border border-input bg-card px-2 py-1 text-sm"
      @change="onChange"
    >
      <option v-for="l in SUPPORTED_LOCALES" :key="l" :value="l">{{ languageName(l) }}</option>
    </select>
  </label>
</template>
