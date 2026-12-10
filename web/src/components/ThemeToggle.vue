<script setup lang="ts">
import { Moon, Sun } from "@lucide/vue";
import { computed } from "vue";
import { useI18n } from "vue-i18n";
import { effectiveTheme, setTheme } from "@/lib/theme";

const { t } = useI18n();
const next = computed(() => (effectiveTheme.value === "dark" ? "light" : "dark"));
const label = computed(() => (next.value === "dark" ? t("theme.toDark") : t("theme.toLight")));
</script>

<template>
  <button
    type="button"
    class="inline-flex items-center gap-1.5 rounded-lg px-2 py-1.5 text-sm text-zinc-700 hover:bg-zinc-200/60 dark:text-zinc-300 dark:hover:bg-zinc-800"
    :aria-label="label"
    :title="label"
    @click="setTheme(next)"
  >
    <Moon v-if="next === 'dark'" class="size-4" aria-hidden="true" />
    <Sun v-else class="size-4" aria-hidden="true" />
    <span class="hidden sm:inline">{{ next === "dark" ? t("theme.dark") : t("theme.light") }}</span>
  </button>
</template>
