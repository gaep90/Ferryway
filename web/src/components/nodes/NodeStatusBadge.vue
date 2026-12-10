<script setup lang="ts">
import { Ban, CircleCheck, Unplug } from "@lucide/vue";
import { computed } from "vue";
import { useI18n } from "vue-i18n";
import type { NodeState } from "@/lib/nodes";
import UiBadge from "../ui/UiBadge.vue";

const props = defineProps<{ state: NodeState }>();
const { t } = useI18n();

// State is given by text and icon, never by colour alone.
const look = computed(
  () =>
    ({
      connected: { tone: "success", icon: CircleCheck },
      unreachable: { tone: "warning", icon: Unplug },
      revoked: { tone: "danger", icon: Ban },
    })[props.state] as { tone: "success" | "warning" | "danger"; icon: typeof CircleCheck },
);
</script>

<template>
  <UiBadge :tone="look.tone" :icon="look.icon" :data-state="state">{{ t(`nodes.state.${state}`) }}</UiBadge>
</template>
