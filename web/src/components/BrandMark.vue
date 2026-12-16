<script setup lang="ts">
import { computed } from "vue";
import { useI18n } from "vue-i18n";
import compactDark from "@/assets/brand/compact-dark.svg?url";
import compactLight from "@/assets/brand/compact-light.svg?url";
import wordmarkDark from "@/assets/brand/wordmark-dark.svg?url";
import wordmarkLight from "@/assets/brand/wordmark-light.svg?url";
import { effectiveTheme } from "@/lib/theme";

// The brand of the kit (branding/logo): the compact symbol, then the wordmark unless `symbol`.
// `-light` files are drawn for light backgrounds, `-dark` for dark ones, so they follow the theme.
// Sizes respect the kit's minimums: symbol 32 px, wordmark 96 px wide (here 120 px).
// The wordmark is the name of the link around it; `decorative` hides it when the name is given
// by other text (the drawer title).
const props = withDefaults(defineProps<{ symbol?: boolean; decorative?: boolean }>(), { symbol: false, decorative: false });
const { t } = useI18n();
const dark = computed(() => effectiveTheme.value === "dark");
</script>

<template>
  <span class="flex shrink-0 items-center gap-1" data-testid="brand">
    <img
      :src="dark ? compactDark : compactLight"
      width="32"
      height="32"
      alt=""
      aria-hidden="true"
      class="size-8 shrink-0"
      data-testid="brand-symbol"
    />
    <img
      v-if="!props.symbol"
      :src="dark ? wordmarkDark : wordmarkLight"
      width="120"
      height="32"
      :alt="props.decorative ? '' : t('app.name')"
      :aria-hidden="props.decorative ? 'true' : undefined"
      class="h-8 w-[7.5rem] shrink-0"
      data-testid="brand-wordmark"
    />
  </span>
</template>
