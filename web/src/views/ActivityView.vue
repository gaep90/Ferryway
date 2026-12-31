<script setup lang="ts">
import { RotateCcw } from "@lucide/vue";
import { computed, ref, watch } from "vue";
import { useI18n } from "vue-i18n";
import { useRoute, useRouter } from "vue-router";
import { activityApi } from "@/api/endpoints";
import type { ActivityFilters, ActivityOperation } from "@/api/types";
import EmptyState from "@/components/EmptyState.vue";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiBadge from "@/components/ui/UiBadge.vue";
import UiButton from "@/components/ui/UiButton.vue";
import UiSelect from "@/components/ui/UiSelect.vue";
import { useLocale } from "@/i18n";
import { ACTIVITY_POLL_MS, ACTIVITY_STATES, KNOWN_TYPES, shortDuration, stateLook, typeKey } from "@/lib/activity";
import { errorKey } from "@/lib/errors";
import { formatDateTime } from "@/lib/format";
import { type PollRun, usePolling } from "@/lib/polling";

/** Operations of every node, newest first. Filters live in the address (shareable links from
 * the stack and node pages: `?stack_id=…&stack=<name>`). */
const { t } = useI18n();
const { locale } = useLocale();
const route = useRoute();
const router = useRouter();

const q = (key: string) => (typeof route.query[key] === "string" ? (route.query[key] as string) : "");
const state = ref(q("state"));
const type = ref(q("type"));
/** Backups started by hand are followed on the stack's page: here only when asked for. */
const origin = ref(q("origin"));
const filters = computed<ActivityFilters>(() => ({
  state: state.value || undefined,
  type: type.value || undefined,
  stack_id: q("stack_id") || undefined,
  node_id: q("node_id") || undefined,
  manual: origin.value === "all" || (!origin.value && q("stack_id")) ? undefined : origin.value === "manual",
}));

const items = ref<ActivityOperation[]>([]);
const cursor = ref<string | null>(null);
/** Older pages loaded with "show older": kept below the refreshed first page. */
const older = ref<ActivityOperation[]>([]);
const loaded = ref(false);
const loadError = ref("");
const stale = ref(false);
const loadingMore = ref(false);

async function load(run: PollRun = { background: false }) {
  try {
    const page = await activityApi.list(filters.value, null, { background: run.background });
    if (older.value.length > 0) {
      // Rows that newer operations pushed off the first page stay in the list.
      const first = new Set(page.items.map((o) => o.id));
      const known = new Set(older.value.map((o) => o.id));
      older.value = [...items.value.filter((o) => !first.has(o.id) && !known.has(o.id)), ...older.value];
    }
    items.value = page.items;
    if (older.value.length === 0) cursor.value = page.next_cursor;
    loaded.value = true;
    loadError.value = "";
    stale.value = false;
  } catch (err) {
    if (loaded.value) stale.value = true;
    else loadError.value = t(errorKey(err));
  }
}
const { refresh } = usePolling(load, ACTIVITY_POLL_MS);

const shown = computed(() => {
  const seen = new Set(items.value.map((o) => o.id));
  return [...items.value, ...older.value.filter((o) => !seen.has(o.id))];
});

async function loadMore() {
  if (!cursor.value) return;
  loadingMore.value = true;
  const asked = JSON.stringify(filters.value);
  try {
    const page = await activityApi.list(filters.value, cursor.value);
    if (asked !== JSON.stringify(filters.value)) return; // the filters changed meanwhile
    older.value = [...older.value, ...page.items];
    cursor.value = page.next_cursor;
  } catch (err) {
    loadError.value = t(errorKey(err));
  } finally {
    loadingMore.value = false;
  }
}

watch([state, type, origin], () => {
  void router.replace({ query: { ...route.query, state: state.value || undefined, type: type.value || undefined, origin: origin.value || undefined } });
});
watch(
  () => JSON.stringify(filters.value),
  () => {
    older.value = [];
    cursor.value = null;
    loaded.value = false;
    void refresh();
  },
);
watch(() => [q("state"), q("type"), q("origin")], ([s, k, o]) => {
  // Back and forward in the browser.
  state.value = s ?? "";
  type.value = k ?? "";
  origin.value = o ?? "";
});

function clearFilters() {
  // The fields follow the address (watcher above); emptying them here would navigate twice.
  void router.replace({ query: {} });
}

const stateOptions = computed(() => [
  { value: "", label: t("activity.filters.any") },
  ...ACTIVITY_STATES.map((s) => ({ value: s, label: t(`activity.states.${s}`) })),
]);
const typeOptions = computed(() => [
  { value: "", label: t("activity.filters.any") },
  ...KNOWN_TYPES.map((k) => ({ value: k, label: t(typeKey(k)!) })),
]);
const originOptions = computed(() => [
  { value: "", label: t("activity.filters.originScheduled") },
  { value: "manual", label: t("activity.filters.originManual") },
  { value: "all", label: t("activity.filters.originAll") },
]);
const scope = computed(() => {
  if (q("stack_id")) return t("activity.filters.stack", { name: q("stack") || q("stack_id") });
  if (q("node_id")) return t("activity.filters.node", { name: q("node") || q("node_id") });
  return "";
});

function typeLabel(op: ActivityOperation): string {
  const key = typeKey(op.type);
  return key ? t(key) : op.type;
}
function requester(op: ActivityOperation): string {
  if (op.requested_by === "system") return t("activity.system");
  return op.requested_by_name ?? t("common.unknown");
}
</script>

<template>
  <section class="space-y-5">
    <div>
      <h1 class="text-2xl font-semibold">{{ t("activity.title") }}</h1>
      <p class="mt-1 text-sm text-muted-foreground">{{ t("activity.intro") }}</p>
    </div>

    <div
      class="flex flex-wrap items-end gap-4 rounded-xl border border-border bg-card p-4"
    >
      <UiSelect v-model="state" class="min-w-44" :label="t('activity.filters.state')" :options="stateOptions" data-testid="filter-state" />
      <UiSelect v-model="type" class="min-w-44" :label="t('activity.filters.type')" :options="typeOptions" data-testid="filter-type" />
      <UiSelect v-if="!q('stack_id')" v-model="origin" class="min-w-44" :label="t('activity.filters.origin')" :options="originOptions" data-testid="filter-origin" />
      <UiBadge v-if="scope" tone="info" data-testid="filter-scope">{{ scope }}</UiBadge>
      <UiButton v-if="state || type || origin || scope" variant="ghost" size="sm" data-testid="filter-reset" @click="clearFilters">
        <RotateCcw class="size-4" aria-hidden="true" />
        {{ t("activity.filters.reset") }}
      </UiButton>
    </div>

    <UiAlert v-if="loadError" variant="error">
      <p>{{ loadError }}</p>
      <UiButton class="mt-3" variant="secondary" size="sm" @click="refresh">{{ t("common.retry") }}</UiButton>
    </UiAlert>
    <UiAlert v-if="stale" variant="warning">{{ t("activity.stale") }}</UiAlert>
    <p v-if="!loaded && !loadError" role="status" class="text-sm text-muted-foreground">{{ t("common.loading") }}</p>
    <EmptyState v-else-if="loaded && shown.length === 0" name="no-results">
      <p class="text-sm text-muted-foreground" data-testid="activity-empty">
        {{ t("activity.empty") }}
      </p>
    </EmptyState>

    <div v-if="shown.length > 0" class="overflow-x-auto rounded-xl border border-border bg-card">
      <table class="w-full min-w-[56rem] text-left text-sm" data-testid="activity-table">
        <thead class="border-b border-border text-xs text-muted-foreground uppercase">
          <tr>
            <th scope="col" class="px-4 py-2.5 font-medium">{{ t("activity.columns.state") }}</th>
            <th scope="col" class="px-4 py-2.5 font-medium">{{ t("activity.columns.type") }}</th>
            <th scope="col" class="px-4 py-2.5 font-medium">{{ t("activity.columns.stack") }}</th>
            <th scope="col" class="px-4 py-2.5 font-medium">{{ t("activity.columns.node") }}</th>
            <th scope="col" class="px-4 py-2.5 font-medium">{{ t("activity.columns.requestedBy") }}</th>
            <th scope="col" class="px-4 py-2.5 font-medium">{{ t("activity.columns.start") }}</th>
            <th scope="col" class="px-4 py-2.5 font-medium">{{ t("activity.columns.duration") }}</th>
            <th scope="col" class="px-4 py-2.5 font-medium">{{ t("activity.columns.downtime") }}</th>
          </tr>
        </thead>
        <tbody class="divide-y divide-border">
          <tr v-for="op in shown" :key="op.id" class="align-middle" :data-testid="`activity-row-${op.id}`">
            <td class="px-4 py-2.5">
              <RouterLink :to="{ name: 'operation', params: { id: op.id } }" class="hover:underline" :data-testid="`activity-link-${op.id}`">
                <UiBadge :tone="stateLook(op.state).tone" :icon="stateLook(op.state).icon">{{ t(`activity.states.${op.state}`) }}</UiBadge>
              </RouterLink>
            </td>
            <td class="px-4 py-2.5">
              {{ typeLabel(op) }}
              <RouterLink
                v-if="op.restore_id"
                :to="{ name: 'restore-run', params: { id: op.restore_id } }"
                class="ml-1 text-xs text-primary hover:underline"
                :data-testid="`activity-restore-${op.id}`"
                >{{ t("restore.links.openRestore") }}</RouterLink
              >
              <RouterLink
                v-if="op.migration_id"
                :to="{ name: 'migration', params: { id: op.migration_id } }"
                class="ml-1 text-xs text-primary hover:underline"
                :data-testid="`activity-migration-${op.id}`"
                >{{ t("migration.links.open") }}</RouterLink
              >
            </td>
            <td class="px-4 py-2.5 break-all">
              <RouterLink
                v-if="op.stack_id"
                :to="{ name: 'stack', params: { id: op.stack_id } }"
                class="text-primary hover:underline"
                >{{ op.stack_name ?? op.stack_id }}</RouterLink
              >
              <span v-else>–</span>
            </td>
            <td class="px-4 py-2.5 break-all">{{ op.node_name ?? (op.node_id ? "–" : t("maintenance.activity.central")) }}</td>
            <td class="px-4 py-2.5">{{ requester(op) }}</td>
            <td class="px-4 py-2.5 whitespace-nowrap">{{ formatDateTime(op.started_at ?? op.sent_at ?? op.created_at, locale) }}</td>
            <td class="px-4 py-2.5 whitespace-nowrap">{{ shortDuration(op.duration_s) || "–" }}</td>
            <td class="px-4 py-2.5 whitespace-nowrap">{{ op.downtime_ms !== null ? shortDuration(op.downtime_ms / 1000) : "–" }}</td>
          </tr>
        </tbody>
      </table>
    </div>
    <UiButton v-if="cursor" variant="secondary" size="sm" :loading="loadingMore" data-testid="activity-more" @click="loadMore">
      {{ t("activity.more") }}
    </UiButton>
  </section>
</template>
