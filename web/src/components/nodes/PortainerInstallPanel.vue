<script setup lang="ts">
import { Anchor, LoaderCircle } from "@lucide/vue";
import { computed, onBeforeUnmount, onMounted, ref } from "vue";
import { useI18n } from "vue-i18n";
import type { NodeInfo } from "@/api/types";
import { nodeState } from "@/lib/nodes";
import UiAlert from "../ui/UiAlert.vue";

/** Progress of an agent installed through Portainer: waits for the node to connect. */
const props = defineProps<{
  name: string;
  instance: string;
  environment: string;
  /** The node, once it appears in the list. */
  node: NodeInfo | null;
}>();
const { t } = useI18n();

/** The central waits up to 2 minutes for the agent (design, "Agent installation through Portainer"). */
const SLOW_AFTER_MS = 2 * 60_000;
const started = Date.now();
const now = ref(Date.now());
let ticker: ReturnType<typeof setInterval> | undefined;
onMounted(() => {
  ticker = setInterval(() => (now.value = Date.now()), 1000);
});
onBeforeUnmount(() => clearInterval(ticker));

const connected = computed(() => props.node !== null && nodeState(props.node) === "connected");
const slow = computed(() => !connected.value && now.value - started >= SLOW_AFTER_MS);
</script>

<template>
  <div class="space-y-4" data-testid="portainer-install-panel">
    <p class="flex items-center gap-1.5 text-sm text-foreground-soft">
      <Anchor class="size-4" aria-hidden="true" />
      {{ t("nodes.portainerInstall.environment", { environment, instance }) }}
    </p>
    <UiAlert v-if="node && connected" variant="success" :title="t('nodes.enrol.connectedTitle', { name: node.name })">
      <span data-testid="install-connected">
        {{
          t("nodes.enrol.connectedText", {
            agent: node.agent_version || t("common.unknown"),
            docker: node.docker_version || t("common.unknown"),
          })
        }}
      </span>
      <p class="mt-1">{{ t("nodes.portainerInstall.howToRemove") }}</p>
    </UiAlert>
    <UiAlert v-else-if="slow" variant="warning" :title="t('nodes.portainerInstall.slowTitle')">
      <span data-testid="install-slow">{{ t("nodes.portainerInstall.slowText") }}</span>
    </UiAlert>
    <p v-if="!connected" class="flex items-center gap-1.5 text-sm text-muted-foreground" role="status">
      <LoaderCircle class="size-4 animate-spin motion-reduce:animate-none" aria-hidden="true" />
      {{ t("nodes.portainerInstall.waiting", { name }) }}
    </p>
  </div>
</template>
