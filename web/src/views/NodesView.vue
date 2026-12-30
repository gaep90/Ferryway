<script setup lang="ts">
import { Anchor, Ban, CircleArrowUp, Clock, Copy, Link, Plus, Server, Terminal, Trash2, TriangleAlert } from "@lucide/vue";
import { computed, reactive, ref, watch } from "vue";
import { useI18n } from "vue-i18n";
import { nodesApi, portainerApi } from "@/api/endpoints";
import type { NodeDeleteResult, NodeEnrollment, NodeInfo, PortainerEnvironment, PortainerInstance } from "@/api/types";
import BrandIllustration from "@/components/BrandIllustration.vue";
import CommandBlock from "@/components/CommandBlock.vue";
import EnrollmentPanel from "@/components/nodes/EnrollmentPanel.vue";
import NodeInventoryDetails from "@/components/nodes/NodeInventoryDetails.vue";
import NodeReach from "@/components/nodes/NodeReach.vue";
import NodeStatusBadge from "@/components/nodes/NodeStatusBadge.vue";
import PortainerInstallPanel from "@/components/nodes/PortainerInstallPanel.vue";
import TypedNameDialog from "@/components/nodes/TypedNameDialog.vue";
import AgentUpdateSettings from "@/components/settings/AgentUpdateSettings.vue";
import StepUpDialog from "@/components/StepUpDialog.vue";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiBadge from "@/components/ui/UiBadge.vue";
import UiButton from "@/components/ui/UiButton.vue";
import UiDialog from "@/components/ui/UiDialog.vue";
import UiInput from "@/components/ui/UiInput.vue";
import UiSelect from "@/components/ui/UiSelect.vue";
import { useLocale } from "@/i18n";
import { errorKey, type ErrorContext } from "@/lib/errors";
import { formatDateTime, formatDuration, formatRelative } from "@/lib/format";
import {
  agentUpdateErrorKey,
  canUpdateAgent,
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
import { EDGE_ENVIRONMENT, installableEnvironment } from "@/lib/stacks";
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
  mode: "code" as "code" | "confirm" | "run",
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
  mode?: "confirm" | "run";
  context: ErrorContext;
  action: (code: string) => Promise<void>;
  after: () => void;
}) {
  success.value = "";
  Object.assign(stepUp, { danger: false, mode: "code", ...opts, open: true });
}

async function onStepUpDone() {
  stepUp.after();
  await refresh();
}

// Update an agent now (phase 3); by itself it happens after an update of the central.
const updating = ref("");
const updateError = ref("");

async function updateAgent(node: NodeInfo) {
  success.value = "";
  updateError.value = "";
  updating.value = node.id;
  try {
    await nodesApi.updateAgent(node.id);
    success.value = t("nodes.update.started", { node: node.name });
  } catch (err) {
    updateError.value = t(agentUpdateErrorKey(err));
  } finally {
    updating.value = "";
    await refresh();
  }
}

// Add a node
const addOpen = ref(false);
const draftName = ref("");
const draftError = ref("");

/** Outside the central's network; `reachReady` once the address it needs is there. */
const remote = ref(false);
const reachReady = ref(true);

/** The name follows the chosen environment until the user writes one. */
const nameTyped = ref(false);

function openAdd(name = "") {
  draftName.value = name;
  nameTyped.value = name !== "";
  draftError.value = "";
  remote.value = false;
  method.value = "portainer";
  envError.value = "";
  addOpen.value = true;
  void loadInstances();
}

// Installation through Portainer: instance → environment (supported type, up, not a node yet).
const method = ref<"command" | "portainer">("portainer");
const instances = ref<PortainerInstance[]>([]);
const instanceId = ref("");
const environments = ref<PortainerEnvironment[]>([]);
const environmentsLoading = ref(false);
const environmentsError = ref("");
const endpointId = ref("");
const envError = ref("");

async function loadInstances() {
  try {
    instances.value = [...(await portainerApi.list())].sort((a, b) => a.name.localeCompare(b.name));
  } catch {
    // Without instances the Portainer option stays disabled and points to Settings.
    instances.value = [];
  }
  const chosen = instanceId.value;
  if (!instances.value.some((i) => i.id === chosen)) instanceId.value = instances.value[0]?.id ?? "";
  if (instances.value.length === 0) method.value = "command";
  else if (instanceId.value === chosen) void loadEnvironments(chosen); // a new choice loads its own
}

async function loadEnvironments(id: string) {
  environments.value = [];
  endpointId.value = "";
  environmentsError.value = "";
  if (!id) return;
  environmentsLoading.value = true;
  try {
    const all = await portainerApi.environments(id);
    if (instanceId.value !== id) return;
    environments.value = all.filter(installableEnvironment).sort((a, b) => a.name.localeCompare(b.name));
    endpointId.value = environments.value[0] ? String(environments.value[0].id) : "";
  } catch (err) {
    if (instanceId.value === id) environmentsError.value = t(errorKey(err, "portainer"));
  } finally {
    if (instanceId.value === id) environmentsLoading.value = false;
  }
}

// An Edge Agent is there because Portainer cannot reach that machine: it is most likely outside.
watch(endpointId, (id) => {
  const env = environments.value.find((e) => String(e.id) === id);
  if (env) remote.value = env.type === EDGE_ENVIRONMENT;
});

watch([instanceId, method], ([id, how]) => {
  if (how === "portainer") void loadEnvironments(id);
});

function freeName(wanted: string): string {
  const base = wanted.trim().slice(0, NODE_NAME_MAX);
  const taken = (name: string) => nodes.value.some((n) => sameNodeName(n.name, name));
  let name = base;
  for (let i = 2; taken(name); i++) name = `${base.slice(0, NODE_NAME_MAX - String(i).length - 1)}-${i}`;
  return name;
}

watch([endpointId, method], () => {
  if (nameTyped.value) return;
  const environment = environments.value.find((e) => String(e.id) === endpointId.value);
  draftName.value = method.value === "portainer" && environment ? freeName(environment.name) : "";
});

const instanceOptions = computed(() => instances.value.map((i) => ({ value: i.id, label: i.name })));
const environmentOptions = computed(() => environments.value.map((e) => ({ value: String(e.id), label: e.name })));

function submitAdd() {
  const name = draftName.value.trim();
  if (!name) draftError.value = t("errors.required");
  else if (name.length > NODE_NAME_MAX) draftError.value = t("errors.nodeNameLength", { max: NODE_NAME_MAX });
  else if (nodes.value.some((n) => sameNodeName(n.name, name))) draftError.value = t("errors.nodeNameTaken");
  else draftError.value = "";
  envError.value = "";
  if (method.value === "portainer") {
    const instance = instances.value.find((i) => i.id === instanceId.value);
    const environment = environments.value.find((e) => String(e.id) === endpointId.value);
    if (!instance || !environment) envError.value = t("errors.required");
    if (draftError.value || envError.value || !instance || !environment) return;
    addOpen.value = false;
    requestPortainerInstall(name, instance, environment);
    return;
  }
  if (draftError.value) return;
  addOpen.value = false;
  requestEnrollment(name);
}

// The enrolment token of a Portainer installation never reaches the browser.
const install = ref<{ name: string; instance: string; environment: string } | null>(null);
const installOpen = ref(false);

function requestPortainerInstall(name: string, instance: PortainerInstance, environment: PortainerEnvironment) {
  askStepUp({
    summary: t("nodes.confirm.portainer", { name, environment: environment.name, instance: instance.name }),
    confirmLabel: t("nodes.add.install"),
    mode: "confirm",
    context: "portainerInstall",
    action: async (code) => {
      await nodesApi.enrollPortainer({ name, instance_id: instance.id, endpoint_id: environment.id, remote: remote.value }, code);
      knownIds.value = new Set(nodes.value.map((n) => n.id));
      install.value = { name, instance: instance.name, environment: environment.name };
    },
    after: () => {
      installOpen.value = true;
    },
  });
}

const installedNode = computed(() => {
  const target = install.value;
  if (!target) return null;
  return nodes.value.find((n) => !knownIds.value.has(n.id) && sameNodeName(n.name, target.name)) ?? null;
});

watch(installOpen, (open) => {
  if (!open) install.value = null;
});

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
    mode: "run",
    context: "createNode",
    action: async (code) => {
      const answer = await nodesApi.enroll(name, remote.value, code);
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

const removal = reactive({
  open: false,
  kind: "delete" as "revoke" | "delete",
  name: "",
  command: "",
  portainerFailed: false,
  agentInUse: false,
});
/** Delete option for a node linked to a Portainer environment (on by default). */
const removeThroughPortainer = ref(true);
const typedPortainerLinked = computed(
  () => typed.kind === "delete" && Boolean(typed.node?.portainer_instance_id && typed.node?.portainer_endpoint_id),
);
watch(
  () => typed.open,
  (open) => {
    if (open) removeThroughPortainer.value = true;
  },
);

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
        if (command) Object.assign(removal, { open: true, kind: "revoke", name: node.name, command, portainerFailed: false, agentInUse: false });
      },
    });
  } else {
    let result: NodeDeleteResult = { command: null, portainerRemoved: null, portainerError: null, agentInUse: false };
    const throughPortainer = typedPortainerLinked.value && removeThroughPortainer.value;
    askStepUp({
      summary: t("nodes.confirm.delete", names),
      confirmLabel: t("nodes.actions.delete"),
      danger: true,
      context: "deleteNode",
      action: async (code) => {
        result = await nodesApi.remove(node.id, typedName, code, throughPortainer);
      },
      after: () => {
        if (result.portainerRemoved === true) {
          success.value = t("nodes.done.deletedPortainer", names);
          return;
        }
        success.value = t("nodes.done.deleted", names);
        if (result.command) {
          const agentInUse = result.agentInUse || result.portainerError === "agent_in_use";
          Object.assign(removal, {
            open: true,
            kind: "delete",
            name: node.name,
            command: result.command,
            portainerFailed: result.portainerRemoved === false && !agentInUse,
            agentInUse,
          });
        }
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
        <p class="mt-1 text-sm text-muted-foreground">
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
    <UiAlert v-if="updateError" variant="error" data-testid="agent-update-error">{{ updateError }}</UiAlert>
    <UiAlert v-if="outdatedCount > 0" variant="info" data-testid="nodes-outdated">
      {{ t("nodes.outdatedSummary", { n: outdatedCount }) }}
    </UiAlert>

    <UiAlert v-if="loadError" variant="error">
      <p>{{ loadError }}</p>
      <UiButton class="mt-3" variant="secondary" size="sm" @click="refresh">{{ t("common.retry") }}</UiButton>
    </UiAlert>
    <p v-else-if="!loaded" role="status" class="text-sm text-muted-foreground">{{ t("common.loading") }}</p>
    <div
      v-else-if="nodes.length === 0"
      class="flex flex-col items-center gap-3 rounded-xl border border-dashed border-input bg-card px-6 py-12 text-center"
      data-testid="nodes-empty"
    >
      <BrandIllustration name="no-nodes" class="w-48 sm:w-64" />
      <p class="font-medium">{{ t("nodes.empty") }}</p>
      <p class="max-w-md text-sm text-muted-foreground">
        {{ auth.isAdmin ? t("nodes.emptyAdmin") : t("nodes.emptyObserver") }}
      </p>
    </div>

    <div
      v-else
      class="overflow-x-auto rounded-xl border border-border bg-card"
    >
      <table class="w-full min-w-[52rem] text-left text-sm" data-testid="nodes-table">
        <thead class="border-b border-border text-xs text-muted-foreground uppercase">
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
        <tbody class="divide-y divide-border">
          <tr v-for="n in nodes" :key="n.id" :data-testid="`node-row-${n.name}`" class="align-top">
            <th scope="row" class="px-4 py-3 font-medium">
              {{ n.name }}
              <span v-if="n.architecture" class="block text-xs font-normal text-muted-foreground">{{ n.architecture }}</span>
              <span v-if="n.remote" class="block text-xs font-normal text-muted-foreground" data-testid="node-remote">{{ t("nodes.reach.far") }}</span>
              <NodeInventoryDetails v-if="n.status !== 'revoked'" :node-id="n.id" :admin="auth.isAdmin" />
            </th>
            <td class="space-y-1.5 px-4 py-3">
              <NodeStatusBadge :state="nodeState(n)" />
              <div v-if="n.status !== 'revoked' && n.portainer_match === 'duplicate_engine_id'" data-testid="duplicate-engine">
                <UiBadge tone="warning" :icon="Copy">{{ t("nodes.duplicateEngine") }}</UiBadge>
                <p class="mt-1 max-w-56 text-xs text-muted-foreground">{{ t("nodes.duplicateEngineHint") }}</p>
              </div>
              <div v-if="n.status !== 'revoked' && n.inventory_stale" data-testid="inventory-stale">
                <UiBadge tone="warning" :icon="TriangleAlert">{{ t("nodes.inventoryStale") }}</UiBadge>
                <p class="mt-1 max-w-56 text-xs text-muted-foreground">{{ t("nodes.inventoryStaleHint") }}</p>
              </div>
              <UiBadge v-if="n.status !== 'revoked' && n.portainer_match === 'matched'" :icon="Link" data-testid="portainer-linked">
                {{ t("nodes.portainerLinked") }}
              </UiBadge>
              <div v-if="clockSkew(n) !== null" data-testid="clock-skew">
                <UiBadge tone="warning" :icon="Clock">{{ t("nodes.clockSkew.badge") }}</UiBadge>
                <p class="mt-1 max-w-56 text-xs text-muted-foreground">
                  {{ t("nodes.clockSkew.text", { amount: formatDuration(clockSkew(n)!, locale) }) }}
                </p>
              </div>
            </td>
            <td class="space-y-1.5 px-4 py-3">
              <p>{{ n.agent_version || t("common.unknown") }}</p>
              <p v-if="typeof n.protocol_version === 'number'" class="text-xs text-muted-foreground">
                {{ t("nodes.protocol", { n: n.protocol_version }) }}
              </p>
              <div v-if="n.agent_update" class="max-w-64 space-y-1" :data-testid="`agent-update-${n.name}`">
                <UiBadge
                  :tone="n.agent_update.state === 'failed' || n.agent_update.state === 'by_hand' ? 'warning' : 'info'"
                  :icon="CircleArrowUp"
                >
                  {{ t(`nodes.update.${n.agent_update.state}`, { version: n.agent_update.version }) }}
                </UiBadge>
                <p v-if="n.agent_update.state === 'by_hand' || n.agent_update.reason" class="text-xs text-muted-foreground">
                  {{ t(`alerts.agentUpdateReasons.${n.agent_update.reason ?? "by_hand"}`) }}
                  <template v-if="n.agent_update.retry_at">
                    {{ t("nodes.update.retry", { time: formatRelative(n.agent_update.retry_at, now, locale) }) }}
                  </template>
                </p>
              </div>
              <UiBadge v-else-if="isOutdated(n)" tone="info" :icon="CircleArrowUp" data-testid="outdated">
                {{ t("nodes.outdated") }}
              </UiBadge>
            </td>
            <td class="space-y-1.5 px-4 py-3">
              <p>{{ n.docker_version || t("common.unknown") }}</p>
              <p v-if="n.docker_api_version" class="text-xs text-muted-foreground">
                {{ t("nodes.dockerApi", { v: n.docker_api_version }) }}
              </p>
              <div v-if="dockerDown(n)" data-testid="docker-down">
                <UiBadge tone="danger" :icon="TriangleAlert">{{ t("nodes.dockerDown") }}</UiBadge>
                <p class="mt-1 max-w-56 text-xs text-muted-foreground">
                  <span v-if="n.docker_error" class="block font-mono break-words" data-testid="docker-error">{{
                    n.docker_error
                  }}</span>
                  {{ t("nodes.dockerDownHint") }}
                </p>
              </div>
              <div v-if="dockerOutdated(n)" data-testid="docker-outdated">
                <UiBadge tone="warning" :icon="CircleArrowUp">{{ t("nodes.dockerOutdated") }}</UiBadge>
                <p class="mt-1 max-w-56 text-xs text-muted-foreground">
                  {{ t("nodes.dockerOutdatedHint", { min: MIN_DOCKER_MAJOR }) }}
                </p>
              </div>
            </td>
            <td class="px-4 py-3 whitespace-nowrap">
              <template v-if="n.last_seen_at">
                <time :datetime="n.last_seen_at">{{ formatRelative(n.last_seen_at, now, locale) }}</time>
                <span class="block text-xs text-muted-foreground">{{ formatDateTime(n.last_seen_at, locale) }}</span>
              </template>
              <span v-else class="text-muted-foreground">{{ t("nodes.never") }}</span>
            </td>
            <td v-if="auth.isAdmin" class="px-4 py-3">
              <div class="flex flex-wrap justify-end gap-1.5">
                <UiButton
                  v-if="canUpdateAgent(n)"
                  variant="secondary"
                  size="sm"
                  :loading="updating === n.id"
                  :data-testid="`update-agent-${n.name}`"
                  @click="updateAgent(n)"
                >
                  <CircleArrowUp class="size-4" aria-hidden="true" />
                  {{ t("nodes.update.now") }}
                </UiButton>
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
    <p v-if="loaded && nodes.length > 0" class="text-xs text-muted-foreground">{{ t("nodes.autoRefresh") }}</p>

    <AgentUpdateSettings v-if="loaded && nodes.length > 0" class="max-w-3xl" :admin="auth.isAdmin" />

    <UiDialog v-model:open="addOpen" :title="t('nodes.add.title')" :description="t('nodes.add.intro')">
      <form class="space-y-4" novalidate @submit.prevent="submitAdd">
        <fieldset class="space-y-2">
          <legend class="text-sm font-medium">{{ t("nodes.add.method") }}</legend>
          <label
            :class="['flex items-start gap-2 text-sm', instances.length === 0 ? 'text-muted-foreground' : '']"
            data-testid="method-portainer"
          >
            <input
              v-model="method"
              type="radio"
              name="method"
              value="portainer"
              :disabled="instances.length === 0"
              class="mt-0.5 size-4 accent-primary"
            />
            <span>
              <span class="flex flex-wrap items-center gap-1.5 font-medium">
                <Anchor class="size-4" aria-hidden="true" />
                {{ t("nodes.add.portainer") }}
              </span>
              <span class="block" :class="instances.length ? 'text-muted-foreground' : ''">{{ t("nodes.add.portainerHint") }}</span>
              <span v-if="instances.length === 0" class="block" data-testid="portainer-none">
                {{ t("nodes.add.noInstance") }} ·
                <RouterLink :to="{ name: 'portainer' }" class="text-primary underline" @click="addOpen = false">{{
                  t("nodes.add.toSettings")
                }}</RouterLink>
              </span>
            </span>
          </label>
          <label class="flex items-start gap-2 text-sm">
            <input v-model="method" type="radio" name="method" value="command" class="mt-0.5 size-4 accent-primary" data-testid="method-command" />
            <span>
              <span class="flex items-center gap-1.5 font-medium">
                <Terminal class="size-4" aria-hidden="true" />
                {{ t("nodes.add.command") }}
              </span>
              <span class="block text-muted-foreground">{{ t("nodes.add.commandHint") }}</span>
            </span>
          </label>
        </fieldset>
        <div v-if="method === 'portainer' && instances.length" class="space-y-3 rounded-lg border border-border p-3" data-testid="portainer-choice">
          <UiSelect v-model="instanceId" :label="t('nodes.add.instance')" :options="instanceOptions" data-testid="portainer-instance" />
          <p v-if="environmentsLoading" role="status" class="text-sm text-muted-foreground">{{ t("nodes.add.loadingEnvironments") }}</p>
          <UiAlert v-else-if="environmentsError" variant="error">{{ environmentsError }}</UiAlert>
          <p v-else-if="environments.length === 0" class="text-sm text-muted-foreground" data-testid="portainer-no-environment">
            {{ t("nodes.add.noEnvironment") }}
          </p>
          <UiSelect
            v-else
            v-model="endpointId"
            :label="t('nodes.add.environment')"
            :hint="t('nodes.add.environmentHint')"
            :options="environmentOptions"
            data-testid="portainer-environment"
          />
          <p v-if="envError" role="alert" class="text-sm text-danger">{{ envError }}</p>
        </div>
        <UiInput
          v-model="draftName"
          @input="nameTyped = true"
          :label="t('nodes.add.name')"
          :hint="t('nodes.add.nameHint')"
          :error="draftError"
          autocomplete="off"
          spellcheck="false"
          :maxlength="NODE_NAME_MAX"
          data-testid="node-name"
        />
        <NodeReach v-if="addOpen" v-model="remote" v-model:ready="reachReady" />
        <div class="flex justify-end gap-2">
          <UiButton variant="secondary" @click="addOpen = false">{{ t("common.cancel") }}</UiButton>
          <UiButton type="submit" :disabled="!reachReady" data-testid="node-add-submit">{{ t(method === "portainer" ? "common.continue" : "nodes.add.create") }}</UiButton>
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

    <UiDialog
      v-model:open="installOpen"
      wide
      :title="t('nodes.portainerInstall.title', { name: install?.name ?? '' })"
      :description="t('nodes.portainerInstall.intro')"
    >
      <PortainerInstallPanel
        v-if="install"
        :name="install.name"
        :instance="install.instance"
        :environment="install.environment"
        :node="installedNode"
      />
      <div class="mt-4 flex justify-end">
        <UiButton variant="secondary" data-testid="install-close" @click="installOpen = false">{{ t("common.close") }}</UiButton>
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
      <ul class="list-disc space-y-1 pl-5 text-sm text-foreground-soft">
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
      <label v-if="typedPortainerLinked" class="flex items-start gap-2 text-sm">
        <input v-model="removeThroughPortainer" type="checkbox" class="mt-0.5 size-4 accent-primary" data-testid="delete-portainer" />
        <span>{{ t("nodes.delete.portainer") }}</span>
      </label>
    </TypedNameDialog>

    <UiDialog
      v-model:open="removal.open"
      wide
      :title="t(removal.kind === 'revoke' ? 'nodes.removal.revokedTitle' : 'nodes.removal.title', { name: removal.name })"
      :description="t(removal.kind === 'revoke' ? 'nodes.removal.revokedIntro' : 'nodes.removal.intro')"
    >
      <UiAlert v-if="removal.portainerFailed" variant="warning" class="mb-3" data-testid="removal-portainer-failed">
        {{ t("nodes.removal.portainerFailed") }}
      </UiAlert>
      <UiAlert v-if="removal.agentInUse" variant="warning" class="mb-3" data-testid="removal-agent-in-use">
        {{ t("nodes.removal.agentInUse") }}
      </UiAlert>
      <CommandBlock v-else :command="removal.command" :label="t('nodes.removal.commandLabel')" />
      <div class="mt-4 flex justify-end">
        <UiButton variant="secondary" data-testid="removal-close" @click="removal.open = false">{{
          t("common.close")
        }}</UiButton>
      </div>
    </UiDialog>

    <StepUpDialog
      v-model:open="stepUp.open"
      :mode="stepUp.mode"
      :summary="stepUp.summary"
      :action="stepUp.action"
      :confirm-label="stepUp.confirmLabel"
      :danger="stepUp.danger"
      :error-context="stepUp.context"
      @done="onStepUpDone"
    />
  </section>
</template>
