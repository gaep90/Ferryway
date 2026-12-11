<script setup lang="ts">
import { CircleDashed, CircleHelp, HeartPulse, Hourglass, TriangleAlert } from "@lucide/vue";
import { computed } from "vue";
import { useI18n } from "vue-i18n";
import UiBadge from "@/components/ui/UiBadge.vue";
import type { HealthState } from "@/lib/stacks";

/** Health of a stack or container as icon and text. */
const props = defineProps<{ state: HealthState }>();
const { t } = useI18n();

const view = computed(() => {
  switch (props.state) {
    case "healthy":
      return { tone: "success" as const, icon: HeartPulse, text: t("stacks.health.healthy") };
    case "unhealthy":
      return { tone: "danger" as const, icon: TriangleAlert, text: t("stacks.health.unhealthy") };
    case "starting":
      return { tone: "info" as const, icon: Hourglass, text: t("stacks.health.starting") };
    case "none":
      return { tone: "neutral" as const, icon: CircleDashed, text: t("stacks.health.none") };
    default:
      return { tone: "neutral" as const, icon: CircleHelp, text: t("stacks.health.unknown") };
  }
});
</script>

<template>
  <UiBadge :tone="view.tone" :icon="view.icon" :data-health="state">{{ view.text }}</UiBadge>
</template>
