<script setup lang="ts">
import { useI18n } from "vue-i18n";
import PortainerSettings from "@/components/settings/PortainerSettings.vue";

const { t } = useI18n();
</script>

<template>
  <section class="max-w-3xl space-y-6">
    <div>
      <h1 class="text-2xl font-semibold">{{ t("nav.portainer") }}</h1>
      <p class="mt-1 text-sm text-muted-foreground">{{ t("portainerPage.intro") }}</p>
    </div>

    <PortainerSettings />
  </section>
</template>
