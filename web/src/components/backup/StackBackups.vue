<script setup lang="ts">
import { Archive, FolderOpen, History, Play, RotateCcw, TriangleAlert } from "@lucide/vue";
import { computed, ref, watch } from "vue";
import { useI18n } from "vue-i18n";
import { type Destination, destinationsApi } from "@/api/destinations";
import { activityApi, backupApi } from "@/api/endpoints";
import type { BackupCopy, BackupDowntime, BackupEstimate, StackDetail } from "@/api/types";
import BackupProgress from "@/components/backup/BackupProgress.vue";
import CopyBrowser from "@/components/backup/CopyBrowser.vue";
import DestinationForm from "@/components/destinations/DestinationForm.vue";
import EmptyState from "@/components/EmptyState.vue";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiBadge from "@/components/ui/UiBadge.vue";
import UiButton from "@/components/ui/UiButton.vue";
import UiSelect from "@/components/ui/UiSelect.vue";
import { useLocale } from "@/i18n";
import { BACKUP_POLL_MS, backupErrorKey, isActive, shortDuration, stateLook } from "@/lib/activity";
import { destinationErrorKey } from "@/lib/destinations";
import { formatBytes, formatDateTime, formatNumber } from "@/lib/format";
import { type PollRun, usePolling } from "@/lib/polling";

/** Backups tab of a stack: "back up now" with the first-copy warning, copies, downtime history. */
const props = defineProps<{ stack: StackDetail; admin: boolean }>();
const emit = defineEmits<{ updated: [] }>();
const { t } = useI18n();
const { locale } = useLocale();

const copies = ref<BackupCopy[] | null>(null);
const downtime = ref<BackupDowntime[] | null>(null);
const estimate = ref<BackupEstimate | null>(null);
const loadError = ref("");

async function load(run: PollRun = { background: false }) {
  try {
    const [c, d] = await Promise.all([
      backupApi.copies(props.stack.id, { background: run.background }),
      backupApi.downtime(props.stack.id, { background: run.background }),
    ]);
    copies.value = c;
    downtime.value = d;
    loadError.value = "";
    // The estimate goes with "back up now" (admin only).
    if (props.admin && (!run.background || estimate.value === null)) {
      estimate.value = await backupApi.estimate(props.stack.id, { background: run.background }).catch(() => null);
    }
  } catch (err) {
    loadError.value = t(backupErrorKey(err));
  }
}
const { refresh } = usePolling(load, BACKUP_POLL_MS);
watch(
  // One getter per value: an array built inside a getter would be new at every refresh.
  [() => props.stack.id, () => props.stack.max_downtime_minutes],
  () => {
    estimate.value = null;
    void refresh();
  },
);

// The copy whose content is open below the table (administrators).
const browsing = ref<BackupCopy | null>(null);

/** The backup followed on this page: the one just started, or one found under way. */
const following = ref("");
const starting = ref(false);
const startError = ref("");
/** Asked only when the stack has no destination yet. */
const choosing = ref(false);
const destinations = ref<Destination[]>([]);
const chosen = ref("");
const formOpen = ref(false);

watch(
  () => props.stack.id,
  async (id) => {
    following.value = "";
    choosing.value = false;
    const last = await activityApi.list({ stack_id: id, type: "backup" }, null, { background: true }).catch(() => null);
    const open = last?.items.find((o) => isActive(o.state));
    if (open && id === props.stack.id && !following.value) following.value = open.id;
  },
  { immediate: true },
);

async function loadDestinations() {
  destinations.value = (await destinationsApi.list()).filter((d) => d.role === "primary" && d.enabled);
  if (!destinations.value.some((d) => d.id === chosen.value)) chosen.value = destinations.value.length === 1 ? destinations.value[0]!.id : "";
}

async function backUpNow() {
  starting.value = true;
  startError.value = "";
  try {
    if (!(await destinationsApi.stackDestination(props.stack.id)).destination_id) {
      if (!choosing.value) {
        await loadDestinations();
        choosing.value = true;
        return;
      }
      if (!chosen.value) return;
      await destinationsApi.setStackDestination(props.stack.id, chosen.value);
    }
    choosing.value = false;
    following.value = (await backupApi.start(props.stack.id)).operation_id;
  } catch (err) {
    startError.value = t(choosing.value ? destinationErrorKey(err) : backupErrorKey(err));
  } finally {
    starting.value = false;
  }
}

async function onDestinationSaved() {
  const before = new Set(destinations.value.map((d) => d.id));
  await loadDestinations().catch(() => undefined);
  chosen.value = destinations.value.find((d) => !before.has(d.id))?.id ?? chosen.value;
}

const question = computed(() => estimate.value?.question ?? null);
/** The yes to a longer stop: this stack's limit goes up, then the backup starts again. */
async function confirmDowntime() {
  const minutes = question.value?.suggested_minutes;
  if (!minutes) return;
  starting.value = true;
  startError.value = "";
  try {
    await backupApi.saveSettings(props.stack.id, {
      max_downtime_minutes: minutes,
      health_timeout_minutes: props.stack.health_timeout_minutes ?? 5,
      full_check: props.stack.full_check ?? false,
    });
    estimate.value = null;
    emit("updated");
    following.value = (await backupApi.start(props.stack.id)).operation_id;
  } catch (err) {
    startError.value = t(backupErrorKey(err));
  } finally {
    starting.value = false;
  }
}

const KINDS = ["scheduled", "manual", "pre_restore", "migration", "image"];
/** The copies of each destination, in the order of their newest one. */
const groups = computed(() => {
  const out = new Map<string, BackupCopy[]>();
  for (const c of copies.value ?? []) {
    const name = c.destination_name ?? "–";
    out.set(name, [...(out.get(name) ?? []), c]);
  }
  return [...out.entries()].map(([name, list]) => ({ name, copies: list }));
});
/** The destination is named once the copies sit on more than one. */
const manyPlaces = computed(() => new Set((copies.value ?? []).flatMap((c) => [c.destination_id ?? "", ...(c.other_places ?? []).map((p) => p.destination_id ?? "")])).size > 1);

function kindLabel(kind: string): string {
  return KINDS.includes(kind) ? t(`backup.copies.kinds.${kind}`) : kind;
}
function downtimeText(ms: number | null): string {
  return ms === null ? "–" : shortDuration(ms / 1000);
}
function outcomeLabel(state: string): string {
  const display = state === "pending" ? "waiting" : state;
  return t(`activity.states.${display}`);
}
</script>

<template>
  <div class="space-y-6" data-testid="stack-backups">
    <section
      v-if="admin"
      class="space-y-3 rounded-xl border border-border bg-card p-5"
      aria-labelledby="backup-now-title"
    >
      <div>
        <h3 id="backup-now-title" class="flex items-center gap-2 text-lg font-semibold">
          <Play class="size-5 text-muted-foreground" aria-hidden="true" />
          {{ t("backup.now.title") }}
        </h3>
        <p class="mt-1 max-w-3xl text-sm text-muted-foreground">{{ t("backup.now.intro") }}</p>
      </div>
      <UiAlert v-if="question" variant="warning" :title="t('backup.estimate.title')" data-testid="backup-downtime-question">
        <p>
          {{
            t("backup.estimate.text", {
              bytes: question.expected_bytes === null ? "–" : formatBytes(question.expected_bytes, locale),
              time: shortDuration(question.expected_s),
              limit: shortDuration(estimate!.limit_s),
            })
          }}
        </p>
        <UiButton v-if="question.suggested_minutes" class="mt-3" size="sm" :loading="starting" data-testid="backup-confirm-downtime" @click="confirmDowntime">
          {{ t("backup.estimate.confirm", { time: shortDuration(question.suggested_minutes * 60) }) }}
        </UiButton>
        <p v-else class="mt-1">{{ t("backup.estimate.tooLong") }}</p>
      </UiAlert>
      <div v-if="choosing" class="max-w-xl space-y-3 rounded-lg border border-border p-4" data-testid="backup-choose-destination">
        <p class="text-sm">{{ destinations.length ? t("backup.now.chooseText") : t("backup.now.noDestination") }}</p>
        <UiSelect
          v-if="destinations.length"
          v-model="chosen"
          :label="t('backup.now.chooseLabel')"
          :options="[
            ...(destinations.length > 1 ? [{ value: '', label: t('destinations.stack.placeholder') }] : []),
            ...destinations.map((d) => ({ value: d.id, label: d.name })),
          ]"
          data-testid="backup-destination"
        />
        <UiButton variant="secondary" size="sm" data-testid="backup-new-destination" @click="formOpen = true">{{ t("destinations.add") }}</UiButton>
      </div>
      <UiButton :loading="starting" :disabled="stack.status === 'missing' || (choosing && !chosen)" data-testid="backup-now" @click="backUpNow">
        <Play class="size-4" aria-hidden="true" />
        {{ choosing ? t("backup.now.useAndStart") : t("backup.now.button") }}
      </UiButton>
      <DestinationForm v-model:open="formOpen" :destination="null" @saved="onDestinationSaved" />
      <UiAlert v-if="startError" variant="error" data-testid="backup-start-error">{{ startError }}</UiAlert>
    </section>

    <BackupProgress v-if="following" :operation-id="following" @finished="refresh" />

    <RouterLink
      :to="{ name: 'activity', query: { stack_id: stack.id, stack: stack.name } }"
      class="inline-block text-sm text-primary hover:underline"
      data-testid="backup-activity-link"
      >{{ t("backup.activityLink") }}</RouterLink
    >

    <UiAlert v-if="loadError" variant="error">
      <p>{{ loadError }}</p>
      <UiButton class="mt-3" variant="secondary" size="sm" @click="refresh">{{ t("common.retry") }}</UiButton>
    </UiAlert>

    <section aria-labelledby="copies-title" class="space-y-2">
      <h3 id="copies-title" class="flex items-center gap-2 text-lg font-semibold">
        <Archive class="size-5 text-muted-foreground" aria-hidden="true" />
        {{ t("backup.copies.title") }}
      </h3>
      <p v-if="copies === null && !loadError" role="status" class="text-sm text-muted-foreground">{{ t("common.loading") }}</p>
      <EmptyState v-else-if="copies && copies.length === 0" name="no-backups" small>
        <p class="text-sm text-muted-foreground" data-testid="copies-empty">
          {{ t("backup.copies.empty") }}
        </p>
      </EmptyState>
      <div v-else-if="copies" class="overflow-x-auto rounded-xl border border-border bg-card">
        <table class="w-full min-w-[44rem] text-left text-sm" data-testid="copies-table">
          <thead class="border-b border-border text-xs text-muted-foreground uppercase">
            <tr>
              <th scope="col" class="px-4 py-2.5 font-medium">{{ t("backup.copies.columns.date") }}</th>
              <th scope="col" class="px-4 py-2.5 font-medium">{{ t("backup.copies.columns.kind") }}</th>
              <th scope="col" class="px-4 py-2.5 font-medium">{{ t("backup.copies.columns.size") }}</th>
              <th scope="col" class="px-4 py-2.5 font-medium">{{ t("backup.copies.columns.added") }}</th>
              <th scope="col" class="px-4 py-2.5 font-medium">{{ t("backup.copies.columns.downtime") }}</th>
              <th scope="col" class="px-4 py-2.5 font-medium">{{ t("backup.copies.columns.state") }}</th>
              <th v-if="admin" scope="col" class="px-4 py-2.5 font-medium"><span class="sr-only">{{ t("restore.copyAction") }}</span></th>
            </tr>
          </thead>
          <tbody v-for="g in groups" :key="g.name" class="divide-y divide-border border-b border-border last:border-b-0">
            <tr v-if="manyPlaces" class="bg-muted">
              <th :colspan="admin ? 7 : 6" scope="rowgroup" class="px-4 py-2 font-medium break-all" data-testid="copy-destination">{{ g.name }}</th>
            </tr>
            <tr v-for="c in g.copies" :key="c.id" :data-testid="`copy-${c.id}`">
              <td class="px-4 py-2.5 whitespace-nowrap">
                <RouterLink
                  v-if="c.operation_id"
                  :to="{ name: 'operation', params: { id: c.operation_id } }"
                  class="text-primary hover:underline"
                  >{{ formatDateTime(c.snapshot_time ?? c.created_at, locale) }}</RouterLink
                >
                <span v-else>{{ formatDateTime(c.snapshot_time ?? c.created_at, locale) }}</span>
              </td>
              <td class="px-4 py-2.5">
                {{ kindLabel(c.kind) }}
                <span v-if="c.other_places?.length" class="block text-xs text-muted-foreground" data-testid="copy-also-on">{{
                  t("backup.copies.alsoOn", { names: c.other_places.map((p) => p.destination_name ?? "–").join(", ") })
                }}</span>
              </td>
              <td class="px-4 py-2.5 whitespace-nowrap">{{ formatBytes(c.size_bytes, locale) || "–" }}</td>
              <td class="px-4 py-2.5 whitespace-nowrap">{{ formatBytes(c.data_added_bytes, locale) || "–" }}</td>
              <td class="px-4 py-2.5 whitespace-nowrap">{{ downtimeText(c.downtime_ms) }}</td>
              <td class="space-x-1 px-4 py-2.5">
                <UiBadge v-if="c.complete" tone="success">{{ t("backup.copies.complete") }}</UiBadge>
                <UiBadge v-else tone="warning" :icon="TriangleAlert" data-testid="copy-incomplete">
                  {{ t("backup.copies.incomplete", { n: formatNumber(c.unreadable_count, locale) }) }}
                </UiBadge>
                <UiBadge v-if="c.definition_only" tone="info" :title="t('backup.copies.definitionOnlyHint')" data-testid="copy-definition-only">
                  {{ t("backup.copies.definitionOnly") }}
                </UiBadge>
                <UiBadge v-if="c.status === 'meta_pending'" tone="info" :title="t('backup.copies.metaPendingHint')" data-testid="copy-meta-pending">
                  {{ t("backup.copies.metaPending") }}
                </UiBadge>
              </td>
              <td v-if="admin" class="space-x-4 px-4 py-2.5 text-right whitespace-nowrap">
                <button
                  v-if="!c.definition_only && c.status !== 'missing'"
                  type="button"
                  class="inline-flex items-center gap-1 text-primary hover:underline"
                  :aria-label="t('browse.actionLabel', { date: formatDateTime(c.snapshot_time ?? c.created_at, locale) })"
                  :data-testid="`copy-browse-${c.id}`"
                  @click="browsing = c"
                >
                  <FolderOpen class="size-4" aria-hidden="true" />
                  {{ t("browse.action") }}
                </button>
                <RouterLink
                  :to="{ name: 'restore-wizard', params: { id: stack.id }, query: { copy: c.id } }"
                  class="inline-flex items-center gap-1 text-primary hover:underline"
                  :aria-label="t('restore.copyActionLabel', { date: formatDateTime(c.snapshot_time ?? c.created_at, locale) })"
                  :data-testid="`copy-restore-${c.id}`"
                >
                  <RotateCcw class="size-4" aria-hidden="true" />
                  {{ t("restore.copyAction") }}
                </RouterLink>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>

    <CopyBrowser v-if="browsing" :key="browsing.id" :copy="browsing" @close="browsing = null" />

    <section aria-labelledby="downtime-title" class="space-y-2">
      <h3 id="downtime-title" class="flex items-center gap-2 text-lg font-semibold">
        <History class="size-5 text-muted-foreground" aria-hidden="true" />
        {{ t("backup.downtime.title") }}
      </h3>
      <p class="text-sm text-muted-foreground">{{ t("backup.downtime.intro") }}</p>
      <p v-if="downtime && downtime.length === 0" class="text-sm text-muted-foreground" data-testid="downtime-empty">
        {{ t("backup.downtime.empty") }}
      </p>
      <div v-else-if="downtime" class="overflow-x-auto rounded-xl border border-border bg-card">
        <table class="w-full min-w-[32rem] text-left text-sm" data-testid="downtime-table">
          <thead class="border-b border-border text-xs text-muted-foreground uppercase">
            <tr>
              <th scope="col" class="px-4 py-2.5 font-medium">{{ t("backup.downtime.columns.at") }}</th>
              <th scope="col" class="px-4 py-2.5 font-medium">{{ t("backup.downtime.columns.downtime") }}</th>
              <th scope="col" class="px-4 py-2.5 font-medium">{{ t("backup.downtime.columns.outcome") }}</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-border">
            <tr v-for="d in downtime" :key="d.operation_id">
              <td class="px-4 py-2.5 whitespace-nowrap">
                <RouterLink :to="{ name: 'operation', params: { id: d.operation_id } }" class="text-primary hover:underline">
                  {{ formatDateTime(d.at, locale) }}
                </RouterLink>
              </td>
              <td class="px-4 py-2.5 whitespace-nowrap">{{ downtimeText(d.downtime_ms) }}</td>
              <td class="space-x-1 px-4 py-2.5">
                <UiBadge :tone="stateLook(d.state).tone" :icon="stateLook(d.state).icon">{{ outcomeLabel(d.state) }}</UiBadge>
                <UiBadge v-if="d.limit_reached" tone="warning" data-testid="downtime-limit-reached">{{ t("backup.downtime.limitReached") }}</UiBadge>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>
  </div>
</template>
