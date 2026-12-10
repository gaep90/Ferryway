<script setup lang="ts">
import { Ban, CircleArrowUp, Clock, Container, Plus, Server, Terminal, Trash2, TriangleAlert } from "@lucide/vue";
import { computed, reactive, ref, watch } from "vue";
import { useI18n } from "vue-i18n";
import { nodesApi } from "@/api/endpoints";
import type { NodeEnrollment, NodeInfo } from "@/api/types";
import CommandBlock from "@/components/CommandBlock.vue";
import EnrollmentPanel from "@/components/nodes/EnrollmentPanel.vue";
import NodeStatusBadge from "@/components/nodes/NodeStatusBadge.vue";
import TypedNameDialog from "@/components/nodes/TypedNameDialog.vue";
import StepUpDialog from "@/components/StepUpDialog.vue";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiBadge from "@/components/ui/UiBadge.vue";
import UiButton from "@/components/ui/UiButton.vue";
import UiDialog from "@/components/ui/UiDialog.vue";
import UiInput from "@/components/ui/UiInput.vue";
import { useLocale } from "@/i18n";
import { errorKey, type ErrorContext } from "@/lib/errors";
import { formatDateTime, formatDuration, formatRelative } from "@/lib/format";
import {
  clockSkew,
  dockerDown,
  dockerOutdated,
  isOutdated,
  MIN_DOCKER_MAJOR,
  NODE_NAME_MAX,
  NODES_POLL_MS,
  nodeState,
  sameNodeName,
} from "@/lib/nodes";
import { type PollRun, usePolling } from "@/lib/polling";
import { useAuthStore } from "@/stores/auth";

const { t } = useI18n();
const { locale } = useLocale();
const auth = useAuthStore();

const nodes = ref<NodeInfo[]>([]);
const loaded = ref(false);
const loadError = ref("");
const refreshFailed = ref(false);
const lastUpdated = ref<number | null>(null);
const now = ref(Date.now());
const success = ref("");

async function load(run: PollRun = { background: false }) {
  try {
    nodes.value = await nodesApi.list({ background: run.background });
    loaded.value = true;
    loadError.value = "";
    refreshFailed.value = false;
    lastUpdated.value = Date.now();
  } catch (err) {
    // Keep showing the last list when a refresh fails; polling retries on its own.
    if (loaded.value) refreshFailed.value = true;
    else loadError.value = t(errorKey(err));
  } finally {
    now.value = Date.now();
  }
}
const { refresh } = usePolling(load, NODES_POLL_MS);

const outdatedCount = computed(() => nodes.value.filter(isOutdated).length);

// Step-up dialog shared by every sensitive action.
const stepUp = reactive({
  open: false,
  summary: "",
  confirmLabel: "",
  danger: false,
  context: "generic" as ErrorContext,
  action: async (_code: string): Promise<void> => {},
  after: (): void => {},
});

watch(
  () => stepUp.open,
  (open) => {
    if (!open) stepUp.action = async () => {};
  },
);

function askStepUp(opts: {
  summary: string;
  confirmLabel: string;
  danger?: boolean;
  context: ErrorContext;
  action: (code: string) => Promise<void>;
  after: () => void;
}) {
  success.value = "";
  Object.assign(stepUp, { danger: false, ...opts, open: true });
}

async function onStepUpDone() {
  stepUp.after();
  await refresh();
}

// Add a node
const addOpen = ref(false);
const draftName = ref("");
const draftError = ref("");

function openAdd(name = "") {
  draftName.value = name;
  draftError.value = "";
  addOpen.value = true;
}

function submitAdd() {
  const name = draftName.value.trim();
  if (!name) draftError.value = t("errors.required");
  else if (name.length > NODE_NAME_MAX) draftError.value = t("errors.nodeNameLength", { max: NODE_NAME_MAX });
  else if (nodes.value.some((n) => sameNodeName(n.name, name))) draftError.value = t("errors.nodeNameTaken");
  else draftError.value = "";
  if (draftError.value) return;
  addOpen.value = false;
  requestEnrollment(name);
}

// The registration command holds a one-time secret: it lives only in this component and is
// dropped as soon as its dialog closes.
const enrolOpen = ref(false);
const enrolment = ref<Omit<NodeEnrollment, "token"> | null>(null);
const enrolName = ref("");
const knownIds = ref<Set<string>>(new Set());

function requestEnrollment(name: string) {
  askStepUp({
    summary: t("nodes.confirm.enrol", { name }),
    confirmLabel: t("nodes.add.create"),
    context: "createNode",
    action: async (code) => {
      const answer = await nodesApi.enroll(name, code);
      // The token itself is not kept: the command already carries it.
      const rest = {
        expires_at: answer.expires_at,
        command: answer.command,
        ca_fingerprint: answer.ca_fingerprint,
        agent_url: answer.agent_url,
      };
      knownIds.value = new Set(nodes.value.map((n) => n.id));
      enrolment.value = rest;
      enrolName.value = name;
    },
    after: () => {
      enrolOpen.value = true;
    },
  });
}

watch(enrolOpen, (open) => {
  if (!open) enrolment.value = null;
});

const enrolledNode = computed(
  () => nodes.value.find((n) => !knownIds.value.has(n.id) && sameNodeName(n.name, enrolName.value)) ?? null,
);

function renewEnrollment() {
  enrolOpen.value = false;
  openAdd(enrolName.value);
}

// Revoke and delete
const typed = reactive({
  open: false,
  kind: "revoke" as "revoke" | "delete",
  node: null as NodeInfo | null,
});

function askTyped(kind: "revoke" | "delete", node: NodeInfo) {
  success.value = "";
  Object.assign(typed, { kind, node: { ...node }, open: true });
}

const removal = reactive({ open: false, kind: "delete" as "revoke" | "delete", name: "", command: "" });

function onTyped(typedName: string) {
  const node = typed.node;
  if (!node) return;
  const names = { name: node.name };
  if (typed.kind === "revoke") {
    let command: string | null = null;
    askStepUp({
      summary: t("nodes.confirm.revoke", names),
      confirmLabel: t("nodes.actions.revoke"),
      danger: true,
      context: "revokeNode",
      action: async (code) => {
        command = await nodesApi.revoke(node.id, typedName, code);
      },
      after: () => {
        success.value = t("nodes.done.revoked", names);
        if (command) Object.assign(removal, { open: true, kind: "revoke", name: node.name, command });
      },
    });
  } else {
    let command: string | null = null;
    askStepUp({
      summary: t("nodes.confirm.delete", names),
      confirmLabel: t("nodes.actions.delete"),
      danger: true,
      context: "deleteNode",
      action: async (code) => {
        command = await nodesApi.remove(node.id, typedName, code);
      },
      after: () => {
        success.value = t("nodes.done.deleted", names);
        if (command) Object.assign(removal, { open: true, kind: "delete", name: node.name, command });
      },
    });
  }
}
</script>

<template>
  <section class="space-y-5">
    <div class="flex flex-wrap items-end justify-between gap-3">
      <div>
        <h1 class="text-2xl font-semibold">{{ t("nodes.title") }}</h1>
        <p class="mt-1 text-sm text-zinc-600 dark:text-zinc-400">
          {{ auth.isAdmin ? t("nodes.intro") : t("nodes.readOnly") }}
        </p>
      </div>
      <UiButton v-if="auth.isAdmin" data-testid="node-add" @click="openAdd()">
        <Plus class="size-4" aria-hidden="true" />
        {{ t("nodes.add.button") }}
      </UiButton>
    </div>

    <UiAlert v-if="success" variant="success" data-testid="nodes-success">{{ success }}</UiAlert>
    <UiAlert v-if="refreshFailed" variant="warning" data-testid="nodes-stale">
      {{ t("nodes.stale", { time: formatDateTime(lastUpdated ? new Date(lastUpdated).toISOString() : null, locale) }) }}
    </UiAlert>
    <UiAlert v-if="outdatedCount > 0" variant="info" data-testid="nodes-outdated">
      {{ t("nodes.outdatedSummary", { n: outdatedCount }) }}
    </UiAlert>

    <UiAlert v-if="loadError" variant="error">
      <p>{{ loadError }}</p>
      <UiButton class="mt-3" variant="secondary" size="sm" @click="refresh">{{ t("common.retry") }}</UiButton>
    </UiAlert>
    <p v-else-if="!loaded" role="status" class="text-sm text-zinc-600 dark:text-zinc-400">{{ t("common.loading") }}</p>
    <div
      v-else-if="nodes.length === 0"
      class="flex flex-col items-center gap-3 rounded-xl border border-dashed border-zinc-300 bg-white px-6 py-12 text-center dark:border-zinc-700 dark:bg-zinc-900"
      data-testid="nodes-empty"
    >
      <Server class="size-10 text-teal-700 dark:text-teal-400" aria-hidden="true" />
      <p class="font-medium">{{ t("nodes.empty") }}</p>
      <p class="max-w-md text-sm text-zinc-600 dark:text-zinc-400">
        {{ auth.isAdmin ? t("nodes.emptyAdmin") : t("nodes.emptyObserver") }}
      </p>
    </div>

    <div
      v-else
      class="overflow-x-auto rounded-xl border border-zinc-200 bg-white dark:border-zinc-800 dark:bg-zinc-900"
    >
      <table class="w-full min-w-[52rem] text-left text-sm" data-testid="nodes-table">
        <thead class="border-b border-zinc-200 text-xs text-zinc-600 uppercase dark:border-zinc-800 dark:text-zinc-400">
          <tr>
            <th scope="col" class="px-4 py-2.5 font-medium">{{ t("nodes.columns.name") }}</th>
            <th scope="col" class="px-4 py-2.5 font-medium">{{ t("nodes.columns.status") }}</th>
            <th scope="col" class="px-4 py-2.5 font-medium">{{ t("nodes.columns.agent") }}</th>
            <th scope="col" class="px-4 py-2.5 font-medium">{{ t("nodes.columns.docker") }}</th>
            <th scope="col" class="px-4 py-2.5 font-medium">{{ t("nodes.columns.lastSeen") }}</th>
            <th v-if="auth.isAdmin" scope="col" class="px-4 py-2.5 font-medium">
              <span class="sr-only">{{ t("nodes.columns.actions") }}</span>
            </th>
          </tr>
        </thead>
        <tbody class="divide-y divide-zinc-200 dark:divide-zinc-800">
          <tr v-for="n in nodes" :key="n.id" :data-testid="`node-row-${n.name}`" class="align-top">
            <th scope="row" class="px-4 py-3 font-medium">
              {{ n.name }}
              <span v-if="n.architecture" class="block text-xs font-normal text-zinc-500">{{ n.architecture }}</span>
            </th>
            <td class="space-y-1.5 px-4 py-3">
              <NodeStatusBadge :state="nodeState(n)" />
              <div v-if="clockSkew(n) !== null" data-testid="clock-skew">
                <UiBadge tone="warning" :icon="Clock">{{ t("nodes.clockSkew.badge") }}</UiBadge>
                <p class="mt-1 max-w-56 text-xs text-zinc-600 dark:text-zinc-400">
                  {{ t("nodes.clockSkew.text", { amount: formatDuration(clockSkew(n)!, locale) }) }}
                </p>
              </div>
            </td>
            <td class="space-y-1.5 px-4 py-3">
              <p>{{ n.agent_version || t("common.unknown") }}</p>
              <p v-if="typeof n.protocol_version === 'number'" class="text-xs text-zinc-500">
                {{ t("nodes.protocol", { n: n.protocol_version }) }}
              </p>
              <UiBadge v-if="isOutdated(n)" tone="info" :icon="CircleArrowUp" data-testid="outdated">
                {{ t("nodes.outdated") }}
              </UiBadge>
            </td>
            <td class="space-y-1.5 px-4 py-3">
              <p>{{ n.docker_version || t("common.unknown") }}</p>
              <p v-if="n.docker_api_version" class="text-xs text-zinc-500">
                {{ t("nodes.dockerApi", { v: n.docker_api_version }) }}
              </p>
              <div v-if="dockerDown(n)" data-testid="docker-down">
                <UiBadge tone="danger" :icon="TriangleAlert">{{ t("nodes.dockerDown") }}</UiBadge>
                <p class="mt-1 max-w-56 text-xs text-zinc-600 dark:text-zinc-400">
                  <span v-if="n.docker_error" class="block font-mono break-words" data-testid="docker-error">{{
                    n.docker_error
                  }}</span>
                  {{ t("nodes.dockerDownHint") }}
                </p>
              </div>
              <div v-if="dockerOutdated(n)" data-testid="docker-outdated">
                <UiBadge tone="warning" :icon="CircleArrowUp">{{ t("nodes.dockerOutdated") }}</UiBadge>
                <p class="mt-1 max-w-56 text-xs text-zinc-600 dark:text-zinc-400">
                  {{ t("nodes.dockerOutdatedHint", { min: MIN_DOCKER_MAJOR }) }}
                </p>
              </div>
            </td>
            <td class="px-4 py-3 whitespace-nowrap">
              <template v-if="n.last_seen_at">
                <time :datetime="n.last_seen_at">{{ formatRelative(n.last_seen_at, now, locale) }}</time>
                <span class="block text-xs text-zinc-500">{{ formatDateTime(n.last_seen_at, locale) }}</span>
              </template>
              <span v-else class="text-zinc-500">{{ t("nodes.never") }}</span>
            </td>
            <td v-if="auth.isAdmin" class="px-4 py-3">
              <div class="flex flex-wrap justify-end gap-1.5">
                <UiButton
                  v-if="n.status !== 'revoked'"
                  variant="secondary"
                  size="sm"
                  :data-testid="`revoke-${n.name}`"
                  @click="askTyped('revoke', n)"
                >
                  <Ban class="size-4" aria-hidden="true" />
                  {{ t("nodes.actions.revoke") }}
                </UiButton>
                <UiButton
                  v-else
                  variant="secondary"
                  size="sm"
                  :data-testid="`delete-${n.name}`"
                  @click="askTyped('delete', n)"
                >
                  <Trash2 class="size-4" aria-hidden="true" />
                  {{ t("nodes.actions.delete") }}
                </UiButton>
              </div>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
    <p v-if="loaded && nodes.length > 0" class="text-xs text-zinc-500">{{ t("nodes.autoRefresh") }}</p>

    <UiDialog v-model:open="addOpen" :title="t('nodes.add.title')" :description="t('nodes.add.intro')">
      <form class="space-y-4" novalidate @submit.prevent="submitAdd">
        <UiInput
          v-model="draftName"
          :label="t('nodes.add.name')"
          :hint="t('nodes.add.nameHint')"
          :error="draftError"
          autocomplete="off"
          spellcheck="false"
          :maxlength="NODE_NAME_MAX"
          data-testid="node-name"
        />
        <fieldset class="space-y-2">
          <legend class="text-sm font-medium">{{ t("nodes.add.method") }}</legend>
          <label class="flex items-start gap-2 text-sm">
            <input type="radio" name="method" value="command" checked class="mt-0.5 size-4 accent-teal-700" />
            <span>
              <span class="flex items-center gap-1.5 font-medium">
                <Terminal class="size-4" aria-hidden="true" />
                {{ t("nodes.add.command") }}
              </span>
              <span class="block text-zinc-600 dark:text-zinc-400">{{ t("nodes.add.commandHint") }}</span>
            </span>
          </label>
          <label class="flex items-start gap-2 text-sm text-zinc-500 dark:text-zinc-500" data-testid="method-portainer">
            <input type="radio" name="method" value="portainer" disabled class="mt-0.5 size-4" />
            <span>
              <span class="flex flex-wrap items-center gap-1.5 font-medium">
                <Container class="size-4" aria-hidden="true" />
                {{ t("nodes.add.portainer") }}
                <UiBadge>{{ t("nodes.add.later") }}</UiBadge>
              </span>
              <span class="block">{{ t("nodes.add.portainerHint") }}</span>
            </span>
          </label>
        </fieldset>
        <div class="flex justify-end gap-2">
          <UiButton variant="secondary" @click="addOpen = false">{{ t("common.cancel") }}</UiButton>
          <UiButton type="submit" data-testid="node-add-submit">{{ t("common.continue") }}</UiButton>
        </div>
      </form>
    </UiDialog>

    <UiDialog
      v-model:open="enrolOpen"
      wide
      :title="t('nodes.enrol.title', { name: enrolName })"
      :description="t('nodes.enrol.intro')"
    >
      <EnrollmentPanel
        v-if="enrolment"
        :enrollment="enrolment"
        :name="enrolName"
        :node="enrolledNode"
        @renew="renewEnrollment"
      />
      <div class="mt-4 flex justify-end">
        <UiButton variant="secondary" data-testid="enrol-close" @click="enrolOpen = false">{{ t("common.close") }}</UiButton>
      </div>
    </UiDialog>

    <TypedNameDialog
      v-model:open="typed.open"
      :name="typed.node?.name ?? ''"
      :title="t(typed.kind === 'revoke' ? 'nodes.revoke.title' : 'nodes.delete.title', { name: typed.node?.name ?? '' })"
      :description="t(typed.kind === 'revoke' ? 'nodes.revoke.intro' : 'nodes.delete.intro')"
      :confirm-label="t('common.continue')"
      @confirm="onTyped"
    >
      <ul class="list-disc space-y-1 pl-5 text-sm text-zinc-700 dark:text-zinc-300">
        <template v-if="typed.kind === 'revoke'">
          <li>{{ t("nodes.revoke.point1") }}</li>
          <li>{{ t("nodes.revoke.point2") }}</li>
          <li>{{ t("nodes.revoke.point3") }}</li>
        </template>
        <template v-else>
          <li>{{ t("nodes.delete.point1") }}</li>
          <li>{{ t("nodes.delete.point2") }}</li>
        </template>
      </ul>
    </TypedNameDialog>

    <UiDialog
      v-model:open="removal.open"
      wide
      :title="t(removal.kind === 'revoke' ? 'nodes.removal.revokedTitle' : 'nodes.removal.title', { name: removal.name })"
      :description="t(removal.kind === 'revoke' ? 'nodes.removal.revokedIntro' : 'nodes.removal.intro')"
    >
      <CommandBlock :command="removal.command" :label="t('nodes.removal.commandLabel')" />
      <div class="mt-4 flex justify-end">
        <UiButton variant="secondary" data-testid="removal-close" @click="removal.open = false">{{
          t("common.close")
        }}</UiButton>
      </div>
    </UiDialog>

    <StepUpDialog
      v-model:open="stepUp.open"
      :summary="stepUp.summary"
      :action="stepUp.action"
      :confirm-label="stepUp.confirmLabel"
      :danger="stepUp.danger"
      :error-context="stepUp.context"
      @done="onStepUpDone"
    />
  </section>
</template>
