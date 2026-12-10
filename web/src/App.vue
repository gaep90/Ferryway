<script setup lang="ts">
import { watch } from "vue";
import { useRoute } from "vue-router";
import AppShell from "@/components/AppShell.vue";
import { isLocale, useLocale } from "@/i18n";
import { useAuthStore } from "@/stores/auth";

const route = useRoute();
const auth = useAuthStore();
const { setLocale } = useLocale();

// The signed-in user's language wins over the browser default.
watch(
  () => auth.user?.language,
  (language) => {
    if (isLocale(language)) setLocale(language);
  },
  { immediate: true },
);
</script>

<template>
  <RouterView v-if="route.meta.bare" />
  <AppShell v-else>
    <RouterView />
  </AppShell>
</template>
