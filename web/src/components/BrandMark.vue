<script setup lang="ts">
import { computed } from "vue";
import { useI18n } from "vue-i18n";
import compactDark from "@/assets/brand/compact-dark.svg?url";
import compactLight from "@/assets/brand/compact-light.svg?url";
import headerDark from "@/assets/brand/header-dark.svg?url";
import headerLight from "@/assets/brand/header-light.svg?url";
import { effectiveTheme } from "@/lib/theme";

// The brand of the kit (branding/logo): the header lock-up (symbol and wordmark, tight crop,
// drawn for 28-32 px height, shown at 32), or the compact symbol alone (32 px) with `symbol`.
// `-light` files are drawn for light backgrounds, `-dark` for dark ones, so they follow the theme.
// The lock-up is the name of the link around it; `decorative` hides it when the name is given
// by other text (the drawer title). The symbol alone is always decorative.
const props = withDefaults(defineProps<{ symbol?: boolean; decorative?: boolean }>(), { symbol: false, decorative: false });
const { t } = useI18n();
const dark = computed(() => effectiveTheme.value === "dark");
</script>

<template>
  <img
    v-if="props.symbol"
    :src="dark ? compactDark : compactLight"
    width="32"
    height="32"
    alt=""
    aria-hidden="true"
    class="size-8 shrink-0"
    data-testid="brand-symbol"
  />
  <img
    v-else
    :src="dark ? headerDark : headerLight"
    width="152"
    height="32"
    :alt="props.decorative ? '' : t('app.name')"
    :aria-hidden="props.decorative ? 'true' : undefined"
    class="h-8 w-[9.5rem] shrink-0"
    data-testid="brand-lockup"
  />
</template>
