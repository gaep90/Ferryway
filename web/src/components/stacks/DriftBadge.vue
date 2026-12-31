<script setup lang="ts">
import { CircleCheck, CircleDashed, CircleHelp, FileDiff, FolderX } from "@lucide/vue";
import { computed } from "vue";
import { useI18n } from "vue-i18n";
import type { DefinitionSource } from "@/api/types";
import UiBadge from "@/components/ui/UiBadge.vue";
import { DRIFT_TONE, type DriftState } from "@/lib/stacks";

/** Definition state as icon and text. */
const props = defineProps<{ state: DriftState; source?: DefinitionSource | null }>();
const { t } = useI18n();

const icons = {
  none: CircleCheck,
  not_applicable: CircleCheck,
  newer: FileDiff,
  moved: FolderX,
  unknown: CircleHelp,
  pending: CircleDashed,
  portainer: CircleDashed,
};

const label = computed(() => {
  switch (props.state) {
    case "none":
      return t("stacks.drift.none");
    case "newer":
      return t("stacks.drift.newer");
    case "moved":
      return t("stacks.drift.moved");
    case "portainer":
      return t("stacks.drift.portainer");
    case "unknown":
      return t("stacks.drift.unknown");
    case "not_applicable":
      return t("stacks.drift.not_applicable", {
        source: props.source === "portainer" ? "Portainer" : "Docker",
      });
    default:
      return t("stacks.drift.pending");
  }
});
</script>

<template>
  <UiBadge :tone="DRIFT_TONE[state]" :icon="icons[state]" :data-drift="state" data-testid="drift">{{ label }}</UiBadge>
</template>
