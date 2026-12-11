<script setup lang="ts">
import { Anchor, Box, Layers } from "@lucide/vue";
import { useI18n } from "vue-i18n";
import type { StackKindLabel } from "@/lib/stacks";

/** Kind of a backup unit as icon and text: Compose project, Portainer stack or Container. */
defineProps<{ kind: StackKindLabel }>();
const { t } = useI18n();
const icons = { compose: Layers, portainer: Anchor, container: Box };
const labels = {
  compose: () => t("stacks.kind.compose"),
  portainer: () => t("stacks.kind.portainer"),
  container: () => t("stacks.kind.container"),
};
</script>

<template>
  <span class="inline-flex items-center gap-1.5 whitespace-nowrap" :data-kind="kind" data-testid="stack-kind">
    <component :is="icons[kind]" class="size-4 shrink-0 text-zinc-500 dark:text-zinc-400" aria-hidden="true" />
    {{ labels[kind]() }}
  </span>
</template>
