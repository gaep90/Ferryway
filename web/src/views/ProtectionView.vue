<script setup lang="ts">
import { useI18n } from "vue-i18n";
import MaintenanceSettings from "@/components/maintenance/MaintenanceSettings.vue";
import CatalogCopySettings from "@/components/settings/CatalogCopySettings.vue";
import RestoreTestSettings from "@/components/settings/RestoreTestSettings.vue";
import { useAuthStore } from "@/stores/auth";

const { t } = useI18n();
const auth = useAuthStore();
</script>

<template>
  <section class="max-w-3xl space-y-6">
    <div>
      <h1 class="text-2xl font-semibold">{{ t("nav.protection") }}</h1>
      <p class="mt-1 text-sm text-muted-foreground">{{ t("protection.intro") }}</p>
    </div>

    <CatalogCopySettings v-if="auth.isAdmin" />

    <MaintenanceSettings :admin="auth.isAdmin" />

    <RestoreTestSettings :admin="auth.isAdmin" />
  </section>
</template>
