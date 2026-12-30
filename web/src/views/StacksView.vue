<script setup lang="ts">
import { Database, RefreshCw, Server, TriangleAlert } from "@lucide/vue";
import { computed, ref, watch } from "vue";
import { useI18n } from "vue-i18n";
import { useRoute, useRouter } from "vue-router";
import { nodesApi, stacksApi } from "@/api/endpoints";
import type { NodeInfo, StackSummary } from "@/api/types";
import BrandIllustration from "@/components/BrandIllustration.vue";
import DriftBadge from "@/components/stacks/DriftBadge.vue";
import HealthLabel from "@/components/stacks/HealthLabel.vue";
import StackKindLabel from "@/components/stacks/StackKindLabel.vue";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiBadge from "@/components/ui/UiBadge.vue";
import UiButton from "@/components/ui/UiButton.vue";
import UiSelect from "@/components/ui/UiSelect.vue";
import { useLocale } from "@/i18n";
import { errorKey } from "@/lib/errors";
import { formatDateTime, formatRelative } from "@/lib/format";
import { type PollRun, usePolling } from "@/lib/polling";
import { containerCounts, driftState, hasDatabase, STACKS_POLL_MS, stackHealth, stackKind } from "@/lib/stacks";
import { useAuthStore } from "@/stores/auth";

const { t } = useI18n();
const { locale } = useLocale();
const auth = useAuthStore();
const route = useRoute();
const router = useRouter();

const nodes = ref<NodeInfo[]>([]);
const stacks = ref<StackSummary[]>([]);
const loaded = ref(false);
const loadError = ref("");
const refreshFailed = ref(false);
const lastUpdated = ref<number | null>(null);
const now = ref(Date.now());
const notice = ref<{ ok: boolean; text: string } | null>(
  typeof route.query.removed === "string" ? { ok: true, text: t("stack.removed", { name: route.query.removed }) } : null,
);

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
// Values from the address are used only when they are valid, so a mistyped address still loads.
const nodeFilter = ref(typeof route.query.node === "string" && UUID.test(route.query.node) ? route.query.node : "");
const statusFilter = ref(
  route.query.status === "present" || route.query.status === "missing" ? route.query.status : "",
);

async function load(run: PollRun = { background: false }) {
  try {
    const [nodeList, stackList] = await Promise.all([
      nodesApi.list({ background: run.background }),
      stacksApi.list({ node_id: nodeFilter.value, status: statusFilter.value }, { background: run.background }),
    ]);
    nodes.value = nodeList;
    stacks.value = stackList;
    loaded.value = true;
    loadError.value = "";
    refreshFailed.value = false;
    lastUpdated.value = Date.now();
  } catch (err) {
    if (loaded.value) refreshFailed.value = true;
    else loadError.value = t(errorKey(err));
  } finally {
    now.value = Date.now();
  }
}
const { refresh } = usePolling(load, STACKS_POLL_MS);

watch([nodeFilter, statusFilter], ([node, status]) => {
  void router.replace({ query: { ...(node ? { node } : {}), ...(status ? { status } : {}) } });
  void refresh();
});

const nodeOptions = computed(() => [
  { value: "", label: t("stacks.allNodes") },
  ...nodes.value.map((n) => ({ value: n.id, label: n.name })),
]);
const statusOptions = computed(() => [
  { value: "", label: t("stacks.statusAll") },
  { value: "present", label: t("stacks.statusPresent") },
  { value: "missing", label: t("stacks.statusMissing") },
]);

interface Group {
  nodeId: string;
  name: string;
  node: NodeInfo | null;
  stacks: StackSummary[];
}

/** Stacks grouped by node, in the order of the nodes list; nodes without stacks are shown only
 * when filtered on, so an empty node still says so. */
const groups = computed<Group[]>(() => {
  const byNode = new Map<string, StackSummary[]>();
  for (const s of stacks.value) {
    if (!byNode.has(s.node_id)) byNode.set(s.node_id, []);
    byNode.get(s.node_id)!.push(s);
  }
  const result: Group[] = [];
  for (const n of nodes.value) {
    const list = byNode.get(n.id);
    byNode.delete(n.id);
    if (list || nodeFilter.value === n.id) result.push({ nodeId: n.id, name: n.name, node: n, stacks: list ?? [] });
  }
  for (const [nodeId, list] of byNode) {
    result.push({ nodeId, name: list[0]?.node_name || t("stacks.unknownNode"), node: null, stacks: list });
  }
  for (const g of result) g.stacks.sort((a, b) => a.name.localeCompare(b.name));
  return result;
});

const inventoryBusy = ref<string | null>(null);

async function requestInventory(group: Group) {
  inventoryBusy.value = group.nodeId;
  notice.value = null;
  try {
    await nodesApi.requestInventory(group.nodeId);
    // Then the definition of each of its stacks; the central queues them and joins one already asked.
    for (const s of stacks.value.filter((x) => x.node_id === group.nodeId && x.status === "present")) {
      await stacksApi.readDefinition(s.id);
    }
    notice.value = { ok: true, text: t("stacks.inventoryRequested", { node: group.name }) };
  } catch (err) {
    notice.value = { ok: false, text: t(errorKey(err, "nodeOperation")) };
  } finally {
    inventoryBusy.value = null;
  }
}
</script>

<template>
  <section class="space-y-5">
    <div>
      <h1 class="text-2xl font-semibold">{{ t("stacks.title") }}</h1>
      <p class="mt-1 max-w-3xl text-sm text-muted-foreground">{{ t("stacks.intro") }}</p>
    </div>

    <div class="flex flex-wrap gap-4">
      <UiSelect v-model="nodeFilter" class="min-w-48" :label="t('stacks.filterNode')" :options="nodeOptions" data-testid="filter-node" />
      <UiSelect v-model="statusFilter" class="min-w-48" :label="t('stacks.filterStatus')" :options="statusOptions" data-testid="filter-status" />
    </div>

    <UiAlert v-if="notice" :variant="notice.ok ? 'success' : 'error'" data-testid="stacks-notice">{{ notice.text }}</UiAlert>
    <UiAlert v-if="refreshFailed" variant="warning" data-testid="stacks-stale">
      {{ t("stacks.stale", { time: formatDateTime(lastUpdated ? new Date(lastUpdated).toISOString() : null, locale) }) }}
    </UiAlert>

    <UiAlert v-if="loadError" variant="error">
      <p>{{ loadError }}</p>
      <UiButton class="mt-3" variant="secondary" size="sm" @click="refresh">{{ t("common.retry") }}</UiButton>
    </UiAlert>
    <p v-else-if="!loaded" role="status" class="text-sm text-muted-foreground">{{ t("common.loading") }}</p>
    <div
      v-else-if="groups.length === 0"
      class="flex flex-col items-center gap-3 rounded-xl border border-dashed border-input bg-card px-6 py-12 text-center"
      data-testid="stacks-empty"
    >
      <BrandIllustration name="no-stacks" class="w-48 sm:w-64" />
      <p class="font-medium">{{ t("stacks.empty") }}</p>
      <p class="max-w-md text-sm text-muted-foreground">
        {{ nodes.length === 0 ? t("stacks.noNodes") : t("stacks.emptyHint") }}
      </p>
    </div>

    <section
      v-for="g in groups"
      :key="g.nodeId"
      class="rounded-xl border border-border bg-card"
      :aria-labelledby="`node-${g.nodeId}`"
      :data-testid="`stack-group-${g.name}`"
    >
      <header class="flex flex-wrap items-center justify-between gap-2 border-b border-border px-4 py-3">
        <h2 :id="`node-${g.nodeId}`" class="flex items-center gap-2 font-semibold">
          <Server class="size-4 text-muted-foreground" aria-hidden="true" />
          {{ g.name }}
          <UiBadge v-if="g.node?.inventory_stale" tone="warning" :icon="TriangleAlert" data-testid="inventory-stale">
            {{ t("nodes.inventoryStale") }}
          </UiBadge>
        </h2>
        <UiButton
          v-if="auth.isAdmin && g.node && g.node.status !== 'revoked'"
          variant="secondary"
          size="sm"
          :loading="inventoryBusy === g.nodeId"
          :data-testid="`inventory-${g.name}`"
          @click="requestInventory(g)"
        >
          <RefreshCw class="size-4" aria-hidden="true" />
          {{ t("stacks.refreshInventory") }}
        </UiButton>
      </header>
      <p v-if="g.stacks.length === 0" class="px-4 py-6 text-sm text-muted-foreground">{{ t("stacks.nodeEmpty") }}</p>
      <div v-else class="overflow-x-auto">
        <table class="w-full min-w-[56rem] text-left text-sm">
          <thead class="border-b border-border text-xs text-muted-foreground uppercase">
            <tr>
              <th scope="col" class="px-4 py-2.5 font-medium">{{ t("stacks.columns.name") }}</th>
              <th scope="col" class="px-4 py-2.5 font-medium">{{ t("stacks.columns.kind") }}</th>
              <th scope="col" class="px-4 py-2.5 font-medium">{{ t("stacks.columns.containers") }}</th>
              <th scope="col" class="px-4 py-2.5 font-medium">{{ t("stacks.columns.health") }}</th>
              <th scope="col" class="px-4 py-2.5 font-medium">{{ t("stacks.columns.definition") }}</th>
              <th scope="col" class="px-4 py-2.5 font-medium">{{ t("stacks.columns.lastSeen") }}</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-border">
            <tr
              v-for="s in g.stacks"
              :key="s.id"
              :data-testid="`stack-row-${s.name}`"
              :class="['align-top', s.status === 'missing' ? 'text-muted-foreground' : '']"
            >
              <th scope="row" class="px-4 py-3 font-medium">
                <RouterLink
                  :to="{ name: 'stack', params: { id: s.id } }"
                  class="text-primary underline-offset-2 hover:underline"
                  >{{ s.name }}</RouterLink
                >
                <span class="mt-1 flex flex-wrap gap-1">
                  <UiBadge v-if="hasDatabase(s)" tone="info" :icon="Database" data-testid="badge-database">
                    {{ t("stacks.badges.database") }}
                  </UiBadge>
                  <UiBadge v-if="s.status === 'missing'" tone="danger" :icon="TriangleAlert" data-testid="badge-missing">
                    {{ t("stacks.badges.missing") }}
                  </UiBadge>
                </span>
              </th>
              <td class="px-4 py-3"><StackKindLabel :kind="stackKind(s)" /></td>
              <td class="px-4 py-3 whitespace-nowrap" data-testid="stack-containers">
                <template v-if="containerCounts(s)">
                  {{ t("stacks.running", { running: containerCounts(s)!.running, total: containerCounts(s)!.total }) }}
                </template>
                <span v-else class="text-muted-foreground">{{ t("common.unknown") }}</span>
              </td>
              <td class="px-4 py-3"><HealthLabel :state="stackHealth(s)" /></td>
              <td class="px-4 py-3"><DriftBadge :state="driftState(s)" :source="s.definition_source" /></td>
              <td class="px-4 py-3 whitespace-nowrap">
                <template v-if="s.last_seen_at">
                  <time :datetime="s.last_seen_at">{{ formatRelative(s.last_seen_at, now, locale) }}</time>
                  <span class="block text-xs text-muted-foreground">{{ formatDateTime(s.last_seen_at, locale) }}</span>
                </template>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>
  </section>
</template>
