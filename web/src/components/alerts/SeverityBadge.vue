<script setup lang="ts">
import { CircleAlert, Info, OctagonAlert, TriangleAlert } from "@lucide/vue";
import { computed } from "vue";
import { useI18n } from "vue-i18n";
import type { Severity } from "@/api/alerts";
import UiBadge from "@/components/ui/UiBadge.vue";
import { SEVERITY_TONE } from "@/lib/alerts";

/** Severity as icon and text (never colour alone). */
const props = defineProps<{ severity: Severity }>();
const { t } = useI18n();
const icons = { critical: OctagonAlert, high: TriangleAlert, medium: CircleAlert, low: Info, info: Info };
const icon = computed(() => icons[props.severity]);
</script>

<template>
  <UiBadge :tone="SEVERITY_TONE[severity]" :icon="icon" :data-testid="`severity-${severity}`">
    {{ t(`alerts.severities.${severity}`) }}
  </UiBadge>
</template>
