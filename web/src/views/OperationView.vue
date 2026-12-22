<script setup lang="ts">
import { ArrowLeft, Ban, CircleX } from "@lucide/vue";
import { computed, nextTick, ref, watch } from "vue";
import { useI18n } from "vue-i18n";
import { useRoute } from "vue-router";
import { ApiError } from "@/api/client";
import { activityApi } from "@/api/endpoints";
import type { ActivityDetail, ActivityLogLine, LogLevel } from "@/api/types";
import TypedNameDialog from "@/components/nodes/TypedNameDialog.vue";
import StepUpDialog from "@/components/StepUpDialog.vue";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiBadge from "@/components/ui/UiBadge.vue";
import UiButton from "@/components/ui/UiButton.vue";
import UiDialog from "@/components/ui/UiDialog.vue";
import UiSelect from "@/components/ui/UiSelect.vue";
import { useLocale } from "@/i18n";
import {
  backupErrorKey,
  isActive,
  isKnownReason,
  stepTexts,
  typeKey,
  OPERATION_POLL_MS,
  shortDuration,
  stateLook,
  STEP_NAMES,
} from "@/lib/activity";
import { destinationErrorKey } from "@/lib/destinations";
import { errorKey } from "@/lib/errors";
import { formatDateTime, formatNumber } from "@/lib/format";
import { isMaintenanceType, reasonCodeKey } from "@/lib/maintenance";
import { childFailureKeys, failureKey, MIGRATION_PARENT_TYPES, migrationsApi } from "@/lib/migrations";
import { type PollRun, usePolling } from "@/lib/polling";
import { formatBytes } from "@/lib/stacks";
import { useAuthStore } from "@/stores/auth";

/** One operation: steps, progress, live log, result; admins cancel or close it. */
const { t, te } = useI18n();
const { locale } = useLocale();
const auth = useAuthStore();
const route = useRoute();

const id = computed(() => String(route.params.id ?? ""));
const op = ref<ActivityDetail | null>(null);
const notFound = ref(false);
const loadError = ref("");
const stale = ref(false);
const notice = ref<{ ok: boolean; text: string } | null>(null);

// Live log: lines after `lastSeq`, kept in order; changing the level starts again.
const LOG_PAGE = 500;
const MAX_LINES = 5000;
const lines = ref<ActivityLogLine[]>([]);
const lastSeq = ref(0);
const logDone = ref(false);
// Lines stored just after the result (the agent flushes its log last) still arrive: the log
// counts as complete only after a few empty reads of a finished operation (about 6 s).
const END_READS = 3;
let emptyAfterEnd = 0;
const level = ref<LogLevel>("info");
const follow = ref(true);
const logBox = ref<HTMLElement | null>(null);

/** The two nodes of the operation's migration, for the texts that name them (read once). */
const migrationNodes = ref<{ id: string; from: string; to: string } | null>(null);
async function loadMigrationNodes() {
  const mid = op.value?.migration_id;
  if (!mid || !op.value?.failure_reason || migrationNodes.value?.id === mid) return;
  const m = await migrationsApi.get(mid, { background: true }).catch(() => null);
  migrationNodes.value = { id: mid, from: m?.from_node_name ?? "–", to: m?.to_node_name ?? "–" };
}

const active = computed(() => !!op.value && isActive(op.value.state));
// The agent's result makes a backup final; the central's own steps (metadata snapshot, close)
// may still run for a while after it, and their outcome and the copy are shown only then.
const settled = computed(() => !!op.value && !active.value && !op.value.steps.some((s) => s.state === "running"));

async function loadLogs(background: boolean) {
  if (logDone.value) return;
  for (let page = 0; page < 10; page++) {
    const requested = level.value;
    const answer = await activityApi.logs(id.value, lastSeq.value, requested, { background });
    if (requested !== level.value) return; // the level changed meanwhile
    if (answer.lines.length) {
      emptyAfterEnd = 0;
      lines.value = [...lines.value, ...answer.lines].slice(-MAX_LINES);
      lastSeq.value = answer.last_seq;
      if (follow.value) {
        await nextTick();
        if (logBox.value) logBox.value.scrollTop = logBox.value.scrollHeight;
      }
    }
    if (answer.lines.length < LOG_PAGE) {
      if (answer.finished && answer.lines.length === 0 && ++emptyAfterEnd >= END_READS) logDone.value = true;
      return;
    }
  }
}

async function load(run: PollRun = { background: false }) {
  // A finished operation whose steps have all ended does not change any more: the timer idles.
  if (settled.value && logDone.value && run.background) return;
  try {
    op.value = await activityApi.get(id.value, { background: run.background });
    loadError.value = "";
    stale.value = false;
    void loadMigrationNodes();
  } catch (err) {
    if (err instanceof ApiError && err.status === 404) notFound.value = true;
    else if (op.value) stale.value = true;
    else loadError.value = t(errorKey(err));
    return;
  }
  try {
    await loadLogs(run.background);
  } catch {
    stale.value = true;
  }
}
const { refresh } = usePolling(load, OPERATION_POLL_MS);

watch(level, () => {
  lines.value = [];
  lastSeq.value = 0;
  logDone.value = false;
  emptyAfterEnd = 0;
  void refresh();
});
watch(id, () => {
  op.value = null;
  notFound.value = false;
  lines.value = [];
  lastSeq.value = 0;
  logDone.value = false;
  emptyAfterEnd = 0;
  notice.value = null;
  void refresh();
});

/** The four stretches of a migration (not its children, whose steps are their own). */
const isMigrationStretch = (type: string | undefined) => (MIGRATION_PARENT_TYPES as readonly string[]).includes(type ?? "");
const typeLabel = computed(() => {
  const type = op.value?.type ?? "";
  const key = typeKey(type);
  return key ? t(key) : type;
});
const title = computed(() => {
  if (!op.value) return "";
  return op.value.stack_name
    ? t("activity.detail.title", { type: typeLabel.value, stack: op.value.stack_name })
    : t("activity.detail.titleNoStack", { type: typeLabel.value, node: op.value.node_name ?? "" });
});
const requester = computed(() => {
  if (!op.value) return "";
  if (op.value.requested_by === "system") return t("activity.system");
  return op.value.requested_by_name ?? t("common.unknown");
});
const steps = computed(() => {
  const known = op.value?.steps ?? [];
  // A migration stretch (phase 2) lists its steps in its own order.
  if (isMigrationStretch(op.value?.type)) return known;
  // Backups list every step; other operations have none.
  return [...known].sort(
    (a, b) =>
      (STEP_NAMES as readonly string[]).indexOf(a.name) - (STEP_NAMES as readonly string[]).indexOf(b.name),
  );
});
/** A step message: the central's codes translated, a node's own detail shown as it came. */
function stepMessage(message: string | null, step = ""): string {
  if (message && isMigrationStretch(op.value?.type) && te(failureKey(message, step))) {
    return t(failureKey(message, step), { from: migrationNodes.value?.from ?? "–", to: migrationNodes.value?.to ?? "–" });
  }
  return stepTexts(message)
    .map((p) => {
      if (p.kind === "step") return t(`activity.steps.messages.${p.key}`, { value: p.value });
      if (p.kind === "reason") {
        const text = t(`activity.reasons.${p.key}`);
        return p.value ? t("activity.steps.withSubject", { text, subject: p.value }) : text;
      }
      return p.text;
    })
    .join(" ");
}
function stepLabel(name: string): string {
  if (isMaintenanceType(name)) return t(`maintenance.activity.types.${name}`);
  // A restore parent (stage 10) has its own steps, named as on its progress page.
  if (op.value?.type === "restore" && te(`restore.steps.${name}`)) return t(`restore.steps.${name}`);
  // A migration stretch (phase 2) names its steps as on the migration page.
  if (isMigrationStretch(op.value?.type) && te(`migration.stepNames.${name}`)) return t(`migration.stepNames.${name}`);
  return (STEP_NAMES as readonly string[]).includes(name) ? t(`activity.steps.names.${name}`) : name;
}
const progress = computed(() => (op.value?.state === "running" ? op.value.progress : null));
const percent = computed(() => {
  const p = progress.value;
  if (!p) return null;
  if (p.percent >= 0) return Math.min(100, p.percent);
  return p.total_bytes > 0 ? Math.min(100, Math.round((p.bytes_done / p.total_bytes) * 100)) : null;
});
const reason = computed(() => {
  const code = op.value?.failure_reason;
  if (!code) return "";
  // A destination change has its own text for some shared codes (and codes of its own).
  if (op.value?.type === "destination.change" && te(`activity.changeReasons.${code}`)) {
    return t(`activity.changeReasons.${code}`);
  }
  // A stretch of a migration and the operations it sends to the nodes have their own codes; an
  // operation of a restore shares the agent's (phase 2). A backup keeps the backup's texts.
  if (op.value?.migration_id && op.value.type !== "backup") {
    const names = { from: migrationNodes.value?.from ?? "–", to: migrationNodes.value?.to ?? "–" };
    if (isMigrationStretch(op.value.type)) {
      const failed = op.value.steps.find((s) => s.state === "failed")?.name;
      const key = failureKey(code, failed);
      if (te(key)) return t(key, names);
    }
    const key = childFailureKeys(code).find((k) => te(k));
    if (key) return t(key, names);
  }
  const maintenanceKey = reasonCodeKey(code);
  if (maintenanceKey && !isKnownReason(code)) return t(maintenanceKey);
  if (isKnownReason(code)) return t(`activity.reasons.${code}`);
  return te(`migration.childFailures.${code}`) ? t(`migration.childFailures.${code}`) : code;
});
const result = computed(() => op.value?.result ?? null);
const unreadable = computed(() => result.value?.unreadable ?? []);
const unreadableCount = computed(() => result.value?.unreadable_count ?? unreadable.value.length);
const levelOptions = computed(() =>
  (["debug", "info", "warn", "error"] as const).map((l) => ({ value: l, label: t(`activity.log.levels.${l}`) })),
);
const levelModel = computed({
  get: () => level.value as string,
  set: (v: string) => (level.value = v as LogLevel),
});

// Cancel (admin). A destination change has its own words and refusals (too late once the
// copies have moved).
const isMove = computed(() => op.value?.type === "destination.change");
const cancelOpen = ref(false);
const cancelling = ref(false);
async function onCancel() {
  cancelling.value = true;
  notice.value = null;
  try {
    await activityApi.cancel(id.value);
    cancelOpen.value = false;
    notice.value = { ok: true, text: t("activity.cancel.done") };
  } catch (err) {
    cancelOpen.value = false;
    notice.value = { ok: false, text: t(isMove.value ? destinationErrorKey(err) : backupErrorKey(err)) };
  } finally {
    cancelling.value = false;
  }
  await refresh();
}

// Close as failed (admin, typed stack name, then step-up).
const closeOpen = ref(false);
const stepUpOpen = ref(false);
const typedName = ref("");
function onTyped(name: string) {
  typedName.value = name;
  stepUpOpen.value = true;
}
async function closeAction(code: string) {
  await activityApi.close(id.value, typedName.value, code);
}
async function onClosed() {
  notice.value = { ok: true, text: t("activity.close.done") };
  await refresh();
}
</script>

<template>
  <section class="space-y-5">
    <RouterLink to="/activity" class="inline-flex items-center gap-1.5 text-sm text-primary hover:underline">
      <ArrowLeft class="size-4" aria-hidden="true" />
      {{ t("activity.detail.back") }}
    </RouterLink>

    <UiAlert v-if="notFound" variant="warning" data-testid="operation-not-found">{{ t("activity.detail.notFound") }}</UiAlert>
    <UiAlert v-else-if="loadError" variant="error">
      <p>{{ loadError }}</p>
      <UiButton class="mt-3" variant="secondary" size="sm" @click="refresh">{{ t("common.retry") }}</UiButton>
    </UiAlert>
    <p v-else-if="!op" role="status" class="text-sm text-muted-foreground">{{ t("common.loading") }}</p>

    <template v-else>
      <header class="flex flex-wrap items-start justify-between gap-3">
        <div class="space-y-2">
          <h1 class="text-2xl font-semibold break-all" data-testid="operation-title">{{ title }}</h1>
          <UiBadge :tone="stateLook(op.state).tone" :icon="stateLook(op.state).icon" data-testid="operation-state">
            {{ t(`activity.states.${op.state}`) }}
          </UiBadge>
        </div>
        <div v-if="auth.isAdmin" class="flex flex-wrap gap-2">
          <UiButton v-if="op.can_cancel" variant="secondary" data-testid="operation-cancel" @click="cancelOpen = true">
            <Ban class="size-4" aria-hidden="true" />
            {{ t("activity.cancel.button") }}
          </UiButton>
          <UiButton v-if="op.can_close && op.stack_name" variant="danger" data-testid="operation-close" @click="closeOpen = true">
            <CircleX class="size-4" aria-hidden="true" />
            {{ t("activity.close.button") }}
          </UiButton>
        </div>
      </header>

      <UiAlert v-if="notice" :variant="notice.ok ? 'success' : 'error'" data-testid="operation-notice">{{ notice.text }}</UiAlert>
      <UiAlert v-if="stale" variant="warning">{{ t("activity.stale") }}</UiAlert>
      <UiAlert v-if="op.state === 'unknown'" variant="warning" data-testid="operation-unknown">
        {{ t("activity.detail.unknown", { time: formatDateTime(op.unknown_since, locale) }) }}
      </UiAlert>
      <UiAlert v-else-if="op.state === 'waiting'" variant="info" data-testid="operation-waiting">{{ t("activity.detail.waiting") }}</UiAlert>
      <UiAlert v-if="op.cancel_requested && active" variant="info">
        {{ t(isMove ? "activity.detail.moveCancelRequested" : "activity.detail.cancelRequested") }}
      </UiAlert>
      <UiAlert v-if="reason" :variant="op.state === 'failed' ? 'error' : 'info'" :title="t('activity.detail.reason')" data-testid="operation-reason">
        {{ reason }}
      </UiAlert>

      <dl class="grid gap-x-6 gap-y-3 rounded-xl border border-border bg-card p-4 text-sm sm:grid-cols-2 lg:grid-cols-4">
        <div v-if="op.stack_id">
          <dt class="text-muted-foreground">{{ t("activity.detail.stack") }}</dt>
          <dd>
            <RouterLink :to="{ name: 'stack', params: { id: op.stack_id } }" class="break-all text-primary hover:underline">
              {{ op.stack_name ?? op.stack_id }}
            </RouterLink>
          </dd>
        </div>
        <div v-if="op.restore_id">
          <dt class="text-muted-foreground">{{ t("restore.links.restore") }}</dt>
          <dd>
            <RouterLink :to="{ name: 'restore-run', params: { id: op.restore_id } }" class="text-primary hover:underline" data-testid="operation-restore">
              {{ t("restore.links.openRestore") }}
            </RouterLink>
          </dd>
        </div>
        <div v-if="op.migration_id">
          <dt class="text-muted-foreground">{{ t("migration.links.migration") }}</dt>
          <dd>
            <RouterLink :to="{ name: 'migration', params: { id: op.migration_id } }" class="text-primary hover:underline" data-testid="operation-migration">
              {{ t("migration.links.open") }}
            </RouterLink>
          </dd>
        </div>
        <div v-if="op.parent_id">
          <dt class="text-muted-foreground">{{ t("restore.links.parent") }}</dt>
          <dd>
            <RouterLink :to="{ name: 'operation', params: { id: op.parent_id } }" class="text-primary hover:underline" data-testid="operation-parent">
              {{ t("restore.links.parentOperation") }}
            </RouterLink>
          </dd>
        </div>
        <div>
          <dt class="text-muted-foreground">{{ t("activity.detail.node") }}</dt>
          <dd class="break-all">{{ op.node_name ?? (op.node_id ? "–" : t("maintenance.activity.central")) }}</dd>
        </div>
        <div>
          <dt class="text-muted-foreground">{{ t("activity.detail.requestedBy") }}</dt>
          <dd>{{ requester }}</dd>
        </div>
        <div>
          <dt class="text-muted-foreground">{{ t("activity.detail.created") }}</dt>
          <dd>{{ formatDateTime(op.created_at, locale) }}</dd>
        </div>
        <div v-if="op.started_at || op.sent_at">
          <dt class="text-muted-foreground">{{ t("activity.detail.started") }}</dt>
          <dd>{{ formatDateTime(op.started_at ?? op.sent_at, locale) }}</dd>
        </div>
        <div v-if="op.finished_at">
          <dt class="text-muted-foreground">{{ t("activity.detail.finished") }}</dt>
          <dd>{{ formatDateTime(op.finished_at, locale) }}</dd>
        </div>
        <div v-if="op.duration_s !== null">
          <dt class="text-muted-foreground">{{ t("activity.detail.duration") }}</dt>
          <dd>{{ shortDuration(op.duration_s) }}</dd>
        </div>
        <div v-if="op.downtime_ms !== null">
          <dt class="text-muted-foreground">{{ t("activity.detail.downtime") }}</dt>
          <dd data-testid="operation-downtime">{{ shortDuration(op.downtime_ms / 1000) }}</dd>
        </div>
      </dl>

      <section v-if="steps.length" aria-labelledby="steps-title" class="space-y-2">
        <h2 id="steps-title" class="text-lg font-semibold">{{ t("activity.steps.title") }}</h2>
        <ol class="divide-y divide-border rounded-xl border border-border bg-card" data-testid="operation-steps">
          <li v-for="s in steps" :key="s.name" class="flex flex-wrap items-center gap-x-4 gap-y-1 px-4 py-2.5 text-sm" :data-testid="`step-${s.name}`">
            <span class="w-40 font-medium">{{ stepLabel(s.name) }}</span>
            <UiBadge :tone="stateLook(s.state).tone" :icon="stateLook(s.state).icon">{{ t(`activity.steps.states.${s.state}`) }}</UiBadge>
            <span v-if="s.duration_s !== null" class="text-muted-foreground">{{ shortDuration(s.duration_s) }}</span>
            <span v-if="s.message" class="w-full text-foreground-soft sm:w-auto">{{ stepMessage(s.message, s.name) }}</span>
          </li>
        </ol>
      </section>

      <section v-if="progress" aria-labelledby="progress-title" class="space-y-2" data-testid="operation-progress">
        <h2 id="progress-title" class="text-lg font-semibold">{{ t("activity.progress.title") }}</h2>
        <div class="space-y-2 rounded-xl border border-border bg-card p-4 text-sm">
          <div
            role="progressbar"
            :aria-valuenow="percent ?? undefined"
            aria-valuemin="0"
            aria-valuemax="100"
            :aria-label="t('activity.progress.title')"
            class="h-2 w-full overflow-hidden rounded-full bg-muted"
          >
            <div class="h-full bg-primary" :style="{ width: `${percent ?? 0}%` }" />
          </div>
          <p>
            {{
              progress.total_bytes > 0
                ? t("activity.progress.read", {
                    done: formatBytes(progress.bytes_done, locale),
                    total: formatBytes(progress.total_bytes, locale),
                  })
                : t("activity.progress.readNoTotal", { done: formatBytes(progress.bytes_done, locale) })
            }}
            <template v-if="progress.total_files > 0">
              ·
              {{
                t("activity.progress.files", {
                  done: formatNumber(progress.files_done, locale),
                  total: formatNumber(progress.total_files, locale),
                })
              }}
            </template>
            <template v-if="progress.seconds_remaining > 0">
              · {{ t("activity.progress.remaining", { time: shortDuration(progress.seconds_remaining) }) }}
            </template>
          </p>
          <p class="text-xs text-muted-foreground">{{ t("activity.progress.note") }}</p>
        </div>
      </section>

      <section v-if="result && op.type === 'backup' && !active" aria-labelledby="result-title" class="space-y-2" data-testid="operation-result">
        <h2 id="result-title" class="text-lg font-semibold">{{ t("activity.result.title") }}</h2>
        <div class="space-y-3 rounded-xl border border-border bg-card p-4 text-sm">
          <dl v-if="op.copy" class="grid gap-x-6 gap-y-3 sm:grid-cols-2 lg:grid-cols-4">
            <div>
              <dt class="text-muted-foreground">{{ t("activity.result.snapshot") }}</dt>
              <dd class="font-mono text-xs" data-testid="result-snapshot">{{ op.copy.data_snapshot_id.slice(0, 12) }}</dd>
            </div>
            <div v-if="op.copy.size_bytes !== null">
              <dt class="text-muted-foreground">{{ t("activity.result.size") }}</dt>
              <dd>{{ formatBytes(op.copy.size_bytes, locale) }}</dd>
            </div>
            <div v-if="op.copy.data_added_bytes !== null">
              <dt class="text-muted-foreground">{{ t("activity.result.added") }}</dt>
              <dd>{{ formatBytes(op.copy.data_added_bytes, locale) }}</dd>
            </div>
            <div>
              <dt class="sr-only">{{ t("activity.result.complete") }}</dt>
              <dd>
                <UiBadge :tone="op.copy.complete ? 'success' : 'warning'" data-testid="result-complete">
                  {{ op.copy.complete ? t("activity.result.complete") : t("activity.result.incomplete") }}
                </UiBadge>
                <UiBadge v-if="op.copy.definition_only" tone="info" class="ml-1" data-testid="result-definition-only">
                  {{ t("activity.result.definitionOnly") }}
                </UiBadge>
              </dd>
            </div>
          </dl>
          <p v-else data-testid="result-no-copy">{{ t("activity.result.noCopy") }}</p>
          <div v-if="unreadableCount > 0" data-testid="result-unreadable">
            <p class="font-medium">{{ t("activity.result.unreadable", { n: formatNumber(unreadableCount, locale) }) }}</p>
            <ul class="mt-1 list-inside list-disc font-mono text-xs break-all">
              <li v-for="path in unreadable" :key="path">{{ path }}</li>
            </ul>
            <p v-if="unreadableCount > unreadable.length" class="mt-1 text-xs text-muted-foreground">
              {{ t("activity.result.moreUnreadable", { n: formatNumber(unreadableCount - unreadable.length, locale) }) }}
            </p>
          </div>
          <div v-if="result.warnings?.length">
            <p class="font-medium">{{ t("activity.result.warnings") }}</p>
            <p class="font-mono text-xs">{{ result.warnings.join(", ") }}</p>
          </div>
        </div>
      </section>

      <section v-if="op.type === 'backup'" aria-labelledby="log-title" class="space-y-2">
        <div class="flex flex-wrap items-end justify-between gap-3">
          <h2 id="log-title" class="text-lg font-semibold">{{ t("activity.log.title") }}</h2>
          <div class="flex flex-wrap items-end gap-4">
            <UiSelect v-model="levelModel" class="min-w-48" :label="t('activity.log.level')" :options="levelOptions" data-testid="log-level" />
            <label class="flex items-center gap-2 pb-2 text-sm">
              <input v-model="follow" type="checkbox" class="size-4 accent-primary" data-testid="log-follow" />
              {{ t("activity.log.follow") }}
            </label>
          </div>
        </div>
        <div
          ref="logBox"
          class="max-h-96 overflow-y-auto rounded-xl border border-border bg-code p-3 font-mono text-xs text-code-foreground"
          role="log"
          aria-live="off"
          :aria-label="t('activity.log.title')"
          data-testid="operation-log"
        >
          <p v-if="lines.length === 0" class="text-code-muted">{{ t("activity.log.empty") }}</p>
          <p v-for="line in lines" :key="line.seq" class="break-all whitespace-pre-wrap" :data-level="line.level">
            <!-- Explicit spaces: the template compiler drops the whitespace between the spans. -->
            <span class="text-muted-foreground">{{ formatDateTime(line.at, locale) }}</span>{{ " " }}<span
              :class="line.level === 'error' ? 'text-code-danger' : line.level === 'warn' ? 'text-code-warning' : 'text-code-muted'"
              >{{ line.level.toUpperCase() }}</span
            >{{ " " }}{{ line.text }}
          </p>
        </div>
      </section>

      <UiDialog v-model:open="cancelOpen" :title="t('activity.cancel.title')" :description="t(isMove ? 'activity.cancel.moveText' : 'activity.cancel.text')">
        <div class="flex flex-wrap justify-end gap-2">
          <UiButton variant="secondary" @click="cancelOpen = false">{{ t("activity.cancel.keep") }}</UiButton>
          <UiButton variant="danger" :loading="cancelling" data-testid="cancel-confirm" @click="onCancel">
            {{ t("activity.cancel.confirm") }}
          </UiButton>
        </div>
      </UiDialog>

      <TypedNameDialog
        v-if="op.stack_name"
        v-model:open="closeOpen"
        :name="op.stack_name"
        :title="t('activity.close.title')"
        :description="t('activity.close.text')"
        :typed-label="t('activity.close.label', { name: op.stack_name })"
        :mismatch-text="t('activity.close.mismatch', { name: op.stack_name })"
        :confirm-label="t('activity.close.button')"
        @confirm="onTyped"
      />
      <StepUpDialog
        v-model:open="stepUpOpen"
        :summary="t('activity.close.summary')"
        :action="closeAction"
        :confirm-label="t('activity.close.button')"
        danger
        error-context="deleteStack"
        @done="onClosed"
      />
    </template>
  </section>
</template>
