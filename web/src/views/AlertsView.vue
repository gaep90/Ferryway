<script setup lang="ts">
import { CheckCheck } from "@lucide/vue";
import { computed, nextTick, ref, watch } from "vue";
import { useI18n } from "vue-i18n";
import { useRoute, useRouter } from "vue-router";
import { type AlertDetail, type AlertItem, alertsApi } from "@/api/alerts";
import { ApiError } from "@/api/client";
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

function message(err: unknown): string {
  const code = err instanceof ApiError ? err.code : null;
  return t(apiErrorKey(code) ?? errorKey(err));
}

async function load(run: PollRun = { background: false }) {
  if (tab.value === "channels") return;
  try {
    const page = await alertsApi.list(tab.value, { background: run.background });
    items.value = page.items;
    hasMore.value = page.has_more;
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
  try {
    const page = await alertsApi.list(tab.value, { before: last.id });
    items.value = [...items.value, ...page.items];
    hasMore.value = page.has_more;
  } catch (err) {
    error.value = message(err);
  }
}

watch(tab, () => {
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
        <p class="mt-1 text-sm text-zinc-600 dark:text-zinc-400">{{ t("alerts.intro") }}</p>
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
      <div role="tablist" :aria-label="t('alerts.tabs.label')" class="flex gap-1 border-b border-zinc-200 dark:border-zinc-800">
        <button
          v-for="(tb, i) in tabs"
          :id="`alerts-tab-${tb.id}`"
          :key="tb.id"
          type="button"
          role="tab"
          :aria-selected="tab === tb.id"
          :aria-controls="`alerts-panel-${tb.id}`"
          :tabindex="tab === tb.id ? 0 : -1"
          :data-testid="`tab-${tb.id}`"
          :class="[
            '-mb-px border-b-2 px-3 py-2 text-sm font-medium',
            tab === tb.id
              ? 'border-teal-700 text-teal-900 dark:border-teal-400 dark:text-teal-100'
              : 'border-transparent text-zinc-600 hover:text-zinc-900 dark:text-zinc-400 dark:hover:text-zinc-100',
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
          <p v-if="!loaded" class="text-sm text-zinc-600 dark:text-zinc-400">{{ t("common.loading") }}</p>
          <p v-else-if="!items.length && !error" class="text-sm text-zinc-600 dark:text-zinc-400" data-testid="alerts-empty">
            {{ tab === "open" ? t("alerts.list.emptyOpen") : t("alerts.list.empty") }}
          </p>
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
