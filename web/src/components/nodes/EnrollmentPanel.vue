<script setup lang="ts">
import { LoaderCircle, RefreshCw, Timer } from "@lucide/vue";
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { useI18n } from "vue-i18n";
import type { NodeEnrollment, NodeInfo } from "@/api/types";
import { enrollmentDeadline, formatCountdown, nodeState } from "@/lib/nodes";
import CommandBlock from "../CommandBlock.vue";
import UiAlert from "../ui/UiAlert.vue";
import UiButton from "../ui/UiButton.vue";

/** The registration command of a new node, its countdown, and the wait for the agent. */
const props = defineProps<{
  enrollment: Omit<NodeEnrollment, "token">;
  name: string;
  /** The node registered with this command, once it appears in the list. */
  node: NodeInfo | null;
}>();
const emit = defineEmits<{ renew: [] }>();
const { t } = useI18n();

const now = ref(Date.now());
const deadline = ref(enrollmentDeadline(props.enrollment.expires_at, now.value));
watch(
  () => props.enrollment,
  (e) => {
    now.value = Date.now();
    deadline.value = enrollmentDeadline(e.expires_at, now.value);
  },
);

let ticker: ReturnType<typeof setInterval> | undefined;
onMounted(() => {
  ticker = setInterval(() => (now.value = Date.now()), 1000);
});
onBeforeUnmount(() => clearInterval(ticker));

const remaining = computed(() => deadline.value - now.value);
const expired = computed(() => remaining.value <= 0);
const connected = computed(() => props.node !== null && nodeState(props.node) === "connected");
</script>

<template>
  <div class="space-y-4" data-testid="enrollment-panel">
    <UiAlert v-if="node && connected" variant="success" :title="t('nodes.enrol.connectedTitle', { name: node.name })">
      <span data-testid="enrol-connected">
        {{
          t("nodes.enrol.connectedText", {
            agent: node.agent_version || t("common.unknown"),
            docker: node.docker_version || t("common.unknown"),
          })
        }}
      </span>
    </UiAlert>
    <UiAlert v-else-if="node" variant="info" :title="t('nodes.enrol.registeredTitle', { name: node.name })">
      {{ t("nodes.enrol.registeredText") }}
    </UiAlert>
    <template v-else-if="expired">
      <UiAlert variant="warning" :title="t('nodes.enrol.expiredTitle')">
        <p data-testid="enrol-expired">{{ t("nodes.enrol.expiredText") }}</p>
        <UiButton class="mt-3" variant="secondary" size="sm" data-testid="enrol-renew" @click="emit('renew')">
          <RefreshCw class="size-4" aria-hidden="true" />
          {{ t("nodes.enrol.renew") }}
        </UiButton>
      </UiAlert>
    </template>
    <template v-else>
      <ol class="list-decimal space-y-1 pl-5 text-sm text-zinc-700 dark:text-zinc-300">
        <li>{{ t("nodes.enrol.step1") }}</li>
        <li>{{ t("nodes.enrol.step2") }}</li>
        <li>{{ t("nodes.enrol.step3") }}</li>
      </ol>
      <CommandBlock :command="enrollment.command" :label="t('nodes.enrol.commandLabel')" :copy-label="t('nodes.enrol.copy')" />
      <UiAlert variant="warning">{{ t("nodes.enrol.secret") }}</UiAlert>
      <div class="flex flex-wrap items-center justify-between gap-3 text-sm">
        <p class="flex items-center gap-1.5 font-medium" role="timer" data-testid="enrol-countdown">
          <Timer class="size-4" aria-hidden="true" />
          {{ t("nodes.enrol.validFor", { time: formatCountdown(remaining) }) }}
        </p>
        <p class="flex items-center gap-1.5 text-zinc-600 dark:text-zinc-400" role="status">
          <LoaderCircle class="size-4 animate-spin motion-reduce:animate-none" aria-hidden="true" />
          {{ t("nodes.enrol.waiting", { name }) }}
        </p>
      </div>
      <details class="rounded-lg border border-zinc-200 px-3 py-2 text-sm dark:border-zinc-700">
        <summary class="cursor-pointer font-medium">{{ t("nodes.enrol.details") }}</summary>
        <dl class="mt-2 space-y-2">
          <div>
            <dt class="text-zinc-600 dark:text-zinc-400">{{ t("nodes.enrol.agentUrl") }}</dt>
            <dd class="font-mono text-xs break-all" data-testid="enrol-url">{{ enrollment.agent_url }}</dd>
          </div>
          <div>
            <dt class="text-zinc-600 dark:text-zinc-400">{{ t("nodes.enrol.fingerprint") }}</dt>
            <dd class="font-mono text-xs break-all" data-testid="enrol-fingerprint">{{ enrollment.ca_fingerprint }}</dd>
          </div>
        </dl>
      </details>
    </template>
  </div>
</template>
