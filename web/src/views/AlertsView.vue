<script setup lang="ts">
import { CheckCheck } from "@lucide/vue";
import { computed, nextTick, ref, watch } from "vue";
import { useI18n } from "vue-i18n";
import { useRoute, useRouter } from "vue-router";
import { type AlertDetail, type AlertItem, alertsApi } from "@/api/alerts";
import { ApiError } from "@/api/client";
import EmptyState from "@/components/EmptyState.vue";
import AlertCard from "@/components/alerts/AlertCard.vue";
import ChannelsPanel from "@/components/alerts/ChannelsPanel.vue";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiButton from "@/components/ui/UiButton.vue";
import { apiErrorKey } from "@/lib/alerts";
import { errorKey } from "@/lib/errors";
import { type PollRun, usePolling } from "@/lib/polling";
import { useAlertsStore } from "@/stores/alerts";
import { useAuthStore } from "@/stores/auth";

/** Alerts page: open and closed alerts, and the channel settings for administrators. A link
 * from a message (`/alerts/<id>`) opens that alert with its deliveries. */
const { t } = useI18n();
const auth = useAuthStore();
const badge = useAlertsStore();
const route = useRoute();
const router = useRouter();

type Tab = "open" | "closed" | "channels";
const tab = ref<Tab>("open");
const tabs = computed<{ id: Tab; label: string }[]>(() => [
  { id: "open", label: t("alerts.tabs.open") },
  { id: "closed", label: t("alerts.tabs.closed") },
  ...(auth.isAdmin ? [{ id: "channels" as const, label: t("alerts.tabs.channels") }] : []),
]);

const items = ref<AlertItem[]>([]);
const hasMore = ref(false);
const loaded = ref(false);
const error = ref("");
const busy = ref(false);
const focused = ref<AlertDetail | null>(null);
const focusError = ref("");

const POLL_MS = 30_000;
/** First page size, and the most rows a background refresh asks for (API limit). */
const PAGE = 50;
const MAX_LIMIT = 200;
/** Bumped when the tab changes: a response for the previous tab is dropped. */
let generation = 0;

function message(err: unknown): string {
  const code = err instanceof ApiError ? err.code : null;
  return t(apiErrorKey(code) ?? errorKey(err));
}

async function load(run: PollRun = { background: false }) {
  if (tab.value === "channels") return;
  const gen = generation;
  try {
    // Refresh the rows already shown (older pages loaded with "show older" included), so a
    // background refresh never shrinks the list while the user scrolls it.
    const limit = Math.min(Math.max(PAGE, items.value.length), MAX_LIMIT);
    const page = await alertsApi.list(tab.value, { background: run.background, limit });
    if (gen !== generation) return;
    const ids = new Set(page.items.map((a) => a.id));
    const last = page.items[page.items.length - 1];
    // Rows beyond what the refresh could ask for are kept as they were.
    const tail = page.has_more && last ? items.value.filter((a) => !ids.has(a.id) && a.id < last.id) : [];
    items.value = [...page.items, ...tail];
    if (!tail.length) hasMore.value = page.has_more;
    error.value = "";
  } catch (err) {
    if (!loaded.value) error.value = message(err);
  } finally {
    loaded.value = true;
  }
  void badge.refresh(run.background);
}
const { refresh } = usePolling(load, POLL_MS);

async function loadMore() {
  const last = items.value[items.value.length - 1];
  if (!last || tab.value === "channels") return;
  const gen = generation;
  try {
    const page = await alertsApi.list(tab.value, { before: last.id, limit: PAGE });
    if (gen !== generation) return; // the tab changed meanwhile
    // A refresh may have run meanwhile: append only rows not shown yet.
    const ids = new Set(items.value.map((a) => a.id));
    items.value = [...items.value, ...page.items.filter((a) => !ids.has(a.id))];
    hasMore.value = page.has_more;
  } catch (err) {
    error.value = message(err);
  }
}

watch(tab, () => {
  generation += 1;
  items.value = [];
  loaded.value = false;
  void refresh();
});

async function openFocused(id: string | undefined) {
  focused.value = null;
  focusError.value = "";
  if (!id) return;
  try {
    focused.value = await alertsApi.get(id);
    tab.value = focused.value.status === "open" ? "open" : "closed";
    if (focused.value.unread) focused.value = await alertsApi.markRead(id);
    void badge.refresh(false);
  } catch (err) {
    focusError.value = err instanceof ApiError && err.status === 404 ? t("alerts.list.notFound") : message(err);
  }
}
watch(
  () => route.params.id,
  (id) => void openFocused(typeof id === "string" ? id : undefined),
  { immediate: true },
);

function replace(updated: AlertDetail) {
  items.value = items.value.map((a) => (a.id === updated.id ? { ...a, ...updated } : a));
  if (focused.value?.id === updated.id) focused.value = updated;
}

async function markRead(id: string) {
  busy.value = true;
  try {
    replace(await alertsApi.markRead(id));
    void badge.refresh(false);
  } catch (err) {
    error.value = message(err);
  } finally {
    busy.value = false;
  }
}

async function markAllRead() {
  busy.value = true;
  try {
    badge.set(await alertsApi.markAllRead());
    await refresh();
  } catch (err) {
    error.value = message(err);
  } finally {
    busy.value = false;
  }
}

async function close(id: string) {
  busy.value = true;
  try {
    replace(await alertsApi.close(id));
    await refresh();
  } catch (err) {
    error.value = message(err);
  } finally {
    busy.value = false;
  }
}

async function onTabKey(event: KeyboardEvent, index: number) {
  const delta = event.key === "ArrowRight" ? 1 : event.key === "ArrowLeft" ? -1 : 0;
  if (!delta) return;
  const next = tabs.value[(index + delta + tabs.value.length) % tabs.value.length]!;
  tab.value = next.id;
  await nextTick();
  document.getElementById(`alerts-tab-${next.id}`)?.focus();
}

async function clearFocus() {
  await router.push({ name: "alerts" });
}

const anyUnread = computed(() => badge.unread > 0);
</script>

<template>
  <section class="space-y-5">
    <div class="flex flex-wrap items-end justify-between gap-3">
      <div>
        <h1 class="text-2xl font-semibold">{{ t("alerts.title") }}</h1>
        <p class="mt-1 text-sm text-muted-foreground">{{ t("alerts.intro") }}</p>
      </div>
      <UiButton v-if="anyUnread" variant="secondary" :disabled="busy" data-testid="mark-all-read" @click="markAllRead">
        <CheckCheck class="size-4" aria-hidden="true" />
        {{ t("alerts.list.markAllRead") }}
      </UiButton>
    </div>

    <UiAlert v-if="focusError" variant="warning">{{ focusError }}</UiAlert>
    <div v-if="focused" class="space-y-2" data-testid="focused-alert">
      <AlertCard :alert="focused" :admin="auth.isAdmin" :busy="busy" highlighted @read="markRead" @close="close" />
      <UiButton size="sm" variant="ghost" @click="clearFocus">{{ t("common.close") }}</UiButton>
    </div>

    <div>
      <div role="tablist" :aria-label="t('alerts.tabs.label')" class="flex gap-1 border-b border-border">
        <button
          v-for="(tb, i) in tabs"
          :id="`alerts-tab-${tb.id}`"
          :key="tb.id"
          type="button"
          role="tab"
          :aria-selected="tab === tb.id"
          :aria-controls="tab === tb.id ? `alerts-panel-${tb.id}` : undefined"
          :tabindex="tab === tb.id ? 0 : -1"
          :data-testid="`tab-${tb.id}`"
          :class="[
            '-mb-px border-b-2 px-3 py-2 text-sm font-medium',
            tab === tb.id
              ? 'border-primary text-primary-ink'
              : 'border-transparent text-muted-foreground hover:text-foreground',
          ]"
          @click="tab = tb.id"
          @keydown="onTabKey($event, i)"
        >
          {{ tb.label }}
        </button>
      </div>
      <div :id="`alerts-panel-${tab}`" role="tabpanel" :aria-labelledby="`alerts-tab-${tab}`" class="pt-5">
        <ChannelsPanel v-if="tab === 'channels' && auth.isAdmin" />
        <template v-else>
          <UiAlert v-if="error" variant="error">{{ error }}</UiAlert>
          <p v-if="!loaded" class="text-sm text-muted-foreground">{{ t("common.loading") }}</p>
          <EmptyState v-else-if="!items.length && !error" name="no-alerts">
            <p class="text-sm text-muted-foreground" data-testid="alerts-empty">
              {{ tab === "open" ? t("alerts.list.emptyOpen") : t("alerts.list.empty") }}
            </p>
          </EmptyState>
          <div class="space-y-3">
            <AlertCard
              v-for="item in items"
              :key="item.id"
              :alert="item"
              :admin="auth.isAdmin"
              :busy="busy"
              @read="markRead"
              @close="close"
            />
          </div>
          <div v-if="hasMore" class="pt-3">
            <UiButton variant="secondary" data-testid="load-more" @click="loadMore">{{ t("alerts.list.loadMore") }}</UiButton>
          </div>
        </template>
      </div>
    </div>
  </section>
</template>
