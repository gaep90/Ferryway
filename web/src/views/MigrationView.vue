<script setup lang="ts">
// The page of one migration (`/migrations/:id`, every role, actions for administrators): the
// checks, the pre-copy, the switch, the result and the closing, rendered from the migration's
// state on the central. Nothing of the wizard lives in the page beyond what is being typed:
// accepted warnings and interface choices are saved on the plan, so a reload or another
// browser shows the same thing. Every action is offered only when the central's `can` flag is
// true. The page polls every 2 s while something runs, every 10 s otherwise.
import { computed, onBeforeUnmount, ref, watch } from "vue";
import { useI18n } from "vue-i18n";
import { useRoute, useRouter } from "vue-router";
import { ApiError } from "@/api/client";
import BrandIllustration from "@/components/BrandIllustration.vue";
import LocalImages from "@/components/migration/LocalImages.vue";
import MacvlanPicker from "@/components/migration/MacvlanPicker.vue";
import MigrationActionDialog from "@/components/migration/MigrationActionDialog.vue";
import MigrationSteps from "@/components/migration/MigrationSteps.vue";
import ProxyReminder from "@/components/migration/ProxyReminder.vue";
import CheckList from "@/components/restore/CheckList.vue";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiBadge from "@/components/ui/UiBadge.vue";
import UiButton from "@/components/ui/UiButton.vue";
import { useLocale } from "@/i18n";
import { stateLook, stepTexts, typeKey } from "@/lib/activity";
import { formatBytes } from "@/lib/destinations";
import { errorKey } from "@/lib/errors";
import { formatDateTime, formatDuration } from "@/lib/format";
import {
  imageItems,
  isLive,
  macvlanItems,
  migrationsApi,
  phaseOf,
  readiness,
  rowId,
  rowKey,
  rowParams,
  sortRows,
  stateTone,
  summaryLines,
  waitingLong,
  type MigrationCheckRow,
  type MigrationChild,
  type MigrationDetail,
} from "@/lib/migrations";
import type { CheckRowView } from "@/lib/restores";
import { usePolling } from "@/lib/polling";
import { useAuthStore } from "@/stores/auth";

const { t, te } = useI18n();
const { locale } = useLocale();
const route = useRoute();
const router = useRouter();
const auth = useAuthStore();
const id = computed(() => String(route.params.id));

const m = ref<MigrationDetail | null>(null);
const error = ref("");
const notFound = ref(false);
/** The central refused the switch with new blocking checks (409 `checks_failed`). */
const changedAtSwitch = ref(false);
/** Why "start on the old node" was refused (arrival node running or not answering). */
const startRefused = ref("");
const saving = ref(false);
const now = ref(Date.now());
const announce = ref("");

let lastFetch = 0;
let force = false;
const { refresh } = usePolling(async ({ background }) => {
  // Every 2 s while something runs; every 10 s otherwise.
  if (m.value && !isLive(m.value) && !force && Date.now() - lastFetch < 10_000) return;
  force = false;
  try {
    m.value = await migrationsApi.get(id.value, { background });
    lastFetch = Date.now();
    now.value = Date.now();
    error.value = "";
  } catch (err) {
    if (err instanceof ApiError && err.status === 404) notFound.value = true;
    else error.value = t(errorKey(err, "migration"));
  }
}, 2000);
watch(id, () => {
  m.value = null;
  notFound.value = false;
  changedAtSwitch.value = false;
  force = true;
  void refresh();
});

// The downtime counter of the switch: the page clock, once a second, never announced.
const clock = setInterval(() => {
  if (m.value?.stopped_at && m.value.state === "switching") now.value = Date.now();
}, 1000);
onBeforeUnmount(() => clearInterval(clock));

async function reload() {
  force = true;
  await refresh();
}

const from = computed(() => m.value?.from_node_name ?? "");
const to = computed(() => m.value?.to_node_name ?? "");
const stack = computed(() => m.value?.stack_name ?? "");
const ctx = computed(() => ({ from: from.value, to: to.value, stack: stack.value }));
const can = computed(() => (auth.isAdmin && m.value ? m.value.can : null));
const phase = computed(() => (m.value ? phaseOf(m.value) : { step: 2, stopped: false }));
const state = computed(() => m.value?.state ?? "");
const when = (v: string | null | undefined) => formatDateTime(v, locale.value);
const bytes = (n: number) => formatBytes(n, locale.value);
const duration = (ms: number) => formatDuration(ms, locale.value);

// Step changes are announced politely; focus never moves (the user may be reading or typing).
const STEP_NAMES = ["target", "checks", "precopy", "switch", "confirm"];
watch(
  () => phase.value.step,
  (step, before) => {
    if (before === undefined || !m.value) return;
    announce.value = t("migration.announce", { n: step, name: t(`migration.wizard.${STEP_NAMES[step - 1]}`) });
  },
);

// ---- checks --------------------------------------------------------------------------------
const rows = computed<MigrationCheckRow[]>(() => (m.value ? sortRows(m.value.checks) : []));
// A refusal shown after an action goes once its cause is gone: no red row left, or the state moved.
watch(m, (next) => {
  if (!next) return;
  if (!next.checks.some((r) => r.level === "red") || !["precopied", "switch_checking", "rolled_back"].includes(next.state)) changedAtSwitch.value = false;
  if (next.state !== "rollback_failed") startRefused.value = "";
});
const rowById = computed(() => new Map(rows.value.map((r) => [rowId(r), r])));
const views = computed<CheckRowView[]>(() =>
  rows.value.map((r) => {
    const params = rowParams(r, ctx.value, { bytes, date: (s) => when(s) });
    if (r.check === "recreate" && r.outcome === "agent_route" && te(`restore.routeReasons.${params.reason}`)) {
      params.reason = t(`restore.routeReasons.${params.reason}`);
    }
    return {
      id: rowId(r),
      level: r.level,
      text: te(rowKey(r)) ? t(rowKey(r), params) : `${r.check}: ${r.outcome}`,
      changed: r.changed,
      acceptLabel: r.check === "images" && r.outcome === "copy" ? t("migration.imagesAccept", { to: to.value }) : undefined,
    };
  }),
);
const levelLabels = computed(() => ({
  red: t("migration.checkLevels.red"),
  yellow: t("migration.checkLevels.yellow"),
  green: t("migration.checkLevels.green"),
}));
const ready = computed(() => (m.value ? readiness(m.value, now.value) : null));
const blockers = computed(() => {
  const r = ready.value;
  if (!r) return [];
  const out: string[] = [];
  if (r.pending) out.push(t("migration.blockedBy.pending"));
  if (r.macvlanMissing.length) out.push(t("migration.blockedBy.macvlan"));
  if (r.red.length) out.push(t("migration.blockedBy.red"));
  if (r.unaccepted.length) out.push(t("migration.blockedBy.yellow"));
  if (r.stale && !r.pending) out.push(t("migration.blockedBy.stale"));
  return out;
});
const showChecks = computed(() => m.value && (m.value.checks.length > 0 || m.value.checks_pending));
const editable = computed(() => Boolean(can.value?.edit_choices) && !saving.value);

async function patch(choices: Partial<MigrationDetail["choices"]>) {
  if (!m.value) return;
  saving.value = true;
  error.value = "";
  try {
    m.value = await migrationsApi.patch(m.value.id, choices);
  } catch (err) {
    error.value = t(errorKey(err, "migration"));
    await reload();
  } finally {
    saving.value = false;
  }
}
const accepted = computed({
  get: () => m.value?.choices.accepted ?? [],
  set: (list: string[]) => void patch({ accepted: list }),
});
function chooseParent(network: string, iface: string) {
  if (!m.value || !iface) return;
  void patch({ macvlan_parents: { ...m.value.choices.macvlan_parents, [network]: iface } });
}

/** A button action: the request, then the detail again; errors shown at the top. */
async function act(fn: () => Promise<unknown>) {
  error.value = "";
  try {
    await fn();
  } catch (err) {
    error.value = t(errorKey(err, "migration"));
  }
  await reload();
}

// ---- dialogs -------------------------------------------------------------------------------
type DialogName =
  | "precopy"
  | "switch"
  | "cancel"
  | "confirm"
  | "return"
  | "close"
  | "startOrigin"
  | "removePrepared"
  | "closeChild";
// Each dialog keeps its own open state so that its step-up dialog outlives it.
const opens = ref<Record<DialogName, boolean>>({
  precopy: false,
  switch: false,
  cancel: false,
  confirm: false,
  return: false,
  close: false,
  startOrigin: false,
  removePrepared: false,
  closeChild: false,
});
function openDialog(name: DialogName) {
  opens.value[name] = true;
}
const copyFirst = ref(true);
const childToClose = ref<MigrationChild | null>(null);

const mid = () => m.value!.id;
async function doPrecopy() {
  await migrationsApi.precopy(mid());
  await reload();
}
async function doSwitch(name: string, code?: string) {
  changedAtSwitch.value = false;
  try {
    await migrationsApi.switch(mid(), name, code ?? "");
  } catch (err) {
    // The central checked again and found a new red: the page shows the new list.
    if (err instanceof ApiError && err.code === "checks_failed") changedAtSwitch.value = true;
    else throw err;
  }
  await reload();
}
async function doCancel() {
  m.value = await migrationsApi.cancel(mid());
  await reload();
}
async function doConfirm(name: string, code?: string) {
  await migrationsApi.confirm(mid(), name, code ?? "");
  await reload();
}
async function doReturn(name: string, code?: string) {
  await migrationsApi.return(mid(), name, copyFirst.value, code ?? "");
  await reload();
}
async function doClose(name: string, code?: string) {
  m.value = await migrationsApi.close(mid(), name, code ?? "");
  await reload();
}
async function doStartOrigin(name: string, code?: string) {
  startRefused.value = "";
  try {
    await migrationsApi.startOrigin(mid(), name, code ?? "");
  } catch (err) {
    if (
      err instanceof ApiError &&
      ["arrival_unreachable", "arrival_running", "arrival_restart_policy", "portainer_deploying"].includes(err.code ?? "")
    ) {
      startRefused.value = t(errorKey(err, "migration"));
    } else throw err;
  }
  await reload();
}
/** Step-up for "remove what was left" after a return only (contract, `remove-prepared`). */
const removeNeedsStepUp = computed(() => state.value === "returned");
async function doRemovePrepared(name: string, code?: string) {
  await migrationsApi.removePrepared(mid(), name, code);
  await reload();
}
async function doCloseChild(name: string, code?: string) {
  if (!childToClose.value) return;
  m.value = await migrationsApi.closeChild(mid(), childToClose.value.id, name, code ?? "");
  await reload();
}
async function retry() {
  error.value = "";
  try {
    const { migration_id } = await migrationsApi.retry(mid());
    await router.push({ name: "migration", params: { id: migration_id } });
  } catch (err) {
    error.value = t(errorKey(err, "migration"));
  }
}

// ---- texts ---------------------------------------------------------------------------------
function failureText(code: string | null | undefined): string {
  if (!code) return "";
  const key = `migration.failures.${code}`;
  return te(key) ? t(key) : t("migration.failures.other", { code });
}
function stepName(name: string | null | undefined): string {
  if (!name) return "";
  const key = `migration.stepNames.${name}`;
  return te(key) ? t(key) : name;
}
function stepState(s: string): string {
  const key = `migration.stepStates.${s}`;
  return te(key) ? t(key) : s;
}
function stepMessage(message: string | null): string {
  return stepTexts(message)
    .map((p) => {
      if (p.kind === "step") return t(`activity.steps.messages.${p.key}`, { value: p.value });
      if (p.kind === "reason") return t(`activity.reasons.${p.key}`);
      return te(`migration.failures.${p.text}`) ? t(`migration.failures.${p.text}`) : p.text;
    })
    .join(" ");
}
function childName(c: MigrationChild): string {
  const key = typeKey(c.type);
  return key ? t(key) : c.type;
}
function percent(c: MigrationChild): number | null {
  const p = c.progress;
  if (!p) return null;
  if (p.percent >= 0) return Math.min(100, Math.round(p.percent));
  return p.total_bytes > 0 ? Math.min(100, Math.round((p.bytes_done / p.total_bytes) * 100)) : null;
}
const stoppedFor = computed(() => (m.value?.stopped_at ? duration(Math.max(0, now.value - Date.parse(m.value.stopped_at))) : ""));
const summary = computed(() =>
  m.value ? summaryLines(m.value, { ...ctx.value, date: (s) => when(s) }, now.value) : [],
);
const hasDatabaseNone = computed(() => Boolean(rowById.value.get("copy_source.database_none")));
const waitingPortainer = computed(() => Boolean(can.value?.portainer_retry));
const prepared = computed(() => {
  const p = m.value?.prepared;
  if (!p) return [];
  return (["containers", "volumes", "networks", "images", "binds"] as const).flatMap((k) => (p[k].length ? [{ kind: k, items: p[k] }] : []));
});
const hasPrepared = computed(() => prepared.value.length > 0 || Boolean(m.value?.prepared?.portainer_stack));
const showSwitch = computed(() => ["precopied", "switch_checking", "rolled_back"].includes(state.value));
const showSteps = computed(() => (m.value?.steps.length ?? 0) > 0);
</script>

<template>
  <section v-if="m" class="mx-auto max-w-4xl space-y-6" data-testid="migration-view" :data-state="m.state">
    <header class="flex items-center gap-6">
      <div class="min-w-0 flex-1 space-y-2">
        <h1 class="text-2xl font-semibold break-all" data-testid="migration-title">{{ t("migration.pageTitle", { stack }) }}</h1>
        <p class="flex flex-wrap items-center gap-2 text-sm">
          <span class="break-all">{{ t("migration.fromTo", { from, to }) }}</span>
          <UiBadge :tone="stateTone(m.state)" :icon="stateLook(phase.stopped ? 'failed' : isLive(m) ? 'running' : 'done').icon" data-testid="migration-state">
            {{ t(`migration.states.${m.state}`) }}
          </UiBadge>
          <span class="text-xs text-muted-foreground">{{ t("migration.updated", { at: when(m.updated_at) }) }}</span>
        </p>
        <MigrationSteps :step="phase.step" :stopped="phase.stopped" />
      </div>
      <BrandIllustration name="migration" class="hidden w-40 shrink-0 md:block" />
    </header>
    <p class="sr-only" role="status" aria-live="polite" data-testid="migration-announce">{{ announce }}</p>

    <UiAlert v-if="error" variant="error" data-testid="migration-error">{{ error }}</UiAlert>
    <UiAlert v-if="!auth.isAdmin" variant="info">{{ t("migration.observerNote") }}</UiAlert>

    <!-- What needs the user: failures and the rollback states -->
    <UiAlert v-if="m.state === 'rolling_back'" variant="warning" data-testid="migration-rolling-back">
      {{ t("migration.rollback.running", { step: stepName(m.failure_step), reason: failureText(m.failure_reason), from, to }) }}
    </UiAlert>
    <UiAlert v-else-if="m.state === 'rolled_back'" variant="success" data-testid="migration-rolled-back">
      <p>{{ t("migration.rollback.done", { from }) }}</p>
      <p v-if="m.failure_reason">{{ failureText(m.failure_reason) }}</p>
      <p v-if="m.downtime_ms !== null">{{ t("migration.result.downtime", { duration: duration(m.downtime_ms) }) }}</p>
      <p>{{ t("migration.rollback.kept", { to }) }}</p>
    </UiAlert>
    <UiAlert v-else-if="m.state === 'rollback_failed'" variant="error" data-testid="migration-rollback-failed">
      <p>{{ t("migration.rollback.failed", { from }) }}</p>
      <p v-if="m.failure_reason">{{ failureText(m.failure_reason) }}</p>
    </UiAlert>
    <UiAlert v-else-if="m.failure_reason && m.state === 'precopied'" variant="warning" data-testid="migration-failure">
      {{ failureText(m.failure_reason) }}
    </UiAlert>
    <UiAlert v-else-if="m.failure_reason && (m.state === 'failed' || m.state === 'cancelled')" variant="error" data-testid="migration-failure">
      <template v-if="phase.step === 3 && m.state === 'failed'">{{ t("migration.precopy.failed", { reason: failureText(m.failure_reason), from }) }}</template>
      <template v-else>{{ failureText(m.failure_reason) }}</template>
    </UiAlert>
    <UiAlert v-if="changedAtSwitch" variant="error" data-testid="migration-changed">{{ t("migration.switch.changedAlert", { to }) }}</UiAlert>

    <!-- Step 5: result and confirmation -->
    <section v-if="phase.step === 5 && m.switched_at && m.state !== 'returned'" class="space-y-4" data-testid="migration-result">
      <UiAlert v-if="m.state === 'pending_confirmation' || m.state === 'closed' || m.state === 'cleaning'" variant="success">
        <p class="font-medium">{{ t("migration.result.success", { stack, to }) }}</p>
        <p>{{ t("migration.result.switchedAt", { at: when(m.switched_at) }) }}</p>
        <p v-if="m.downtime_ms !== null">{{ t("migration.result.downtime", { duration: duration(m.downtime_ms) }) }}</p>
        <p>
          {{ t("migration.result.rounds", { to }) }}
          <RouterLink :to="{ name: 'stack', params: { id: m.stack_id } }" class="text-primary hover:underline">{{ t("migration.result.stackLink") }}</RouterLink>
        </p>
      </UiAlert>
      <ProxyReminder :migration="m" :from="from" :to="to" />

      <section v-if="m.left && m.state !== 'closed'" class="space-y-2 text-sm" data-testid="migration-left">
        <h2 class="text-lg font-semibold">{{ t("migration.old.title", { from }) }}</h2>
        <p>{{ t("migration.old.help") }}</p>
        <ul class="list-disc space-y-0.5 pl-5">
          <li v-for="c in m.left.containers" :key="`c-${c}`" class="break-all">{{ c }}</li>
          <li v-for="v in m.left.volumes" :key="`v-${v.name}`" class="break-all">
            {{ v.name }}<template v-if="v.size !== null"> ({{ bytes(v.size) }})</template>
          </li>
          <li v-for="b in m.left.binds" :key="`b-${b}`" class="font-mono break-all">{{ b }}</li>
        </ul>
        <template v-if="m.left.kept.length">
          <p class="text-muted-foreground">{{ t("migration.old.kept", { from }) }}</p>
          <ul class="list-disc pl-5 text-muted-foreground">
            <li v-for="k in m.left.kept" :key="`${k.kind}-${k.name}`" class="break-all">{{ t("migration.old.keptItem", { name: k.name, kind: k.kind }) }}</li>
          </ul>
        </template>
      </section>
      <p v-if="m.state === 'pending_confirmation'" class="text-sm" data-testid="migration-waiting">{{ t("migration.waiting", { date: when(m.switched_at) }) }}</p>
      <UiAlert v-if="waitingLong(m)" variant="warning" data-testid="migration-waiting-long">{{ t("migration.waitingLong", { days: m.waiting_days ?? 0 }) }}</UiAlert>
      <UiAlert v-if="m.state === 'cleaning'" variant="info">{{ t("migration.confirm.cleaning", { from }) }}</UiAlert>
      <UiAlert v-if="m.state === 'cleaning' && m.failure_reason" variant="warning" data-testid="migration-cleanup-failed">
        {{ t("migration.confirm.cleanupFailed", { from, reason: failureText(m.failure_reason) }) }}
      </UiAlert>
      <p v-if="m.confirmed_at" class="text-sm text-muted-foreground" data-testid="migration-confirmed">
        {{ t("migration.record.confirmedBy", { user: m.confirmed_by ?? "", date: when(m.confirmed_at) }) }}
      </p>
    </section>
    <UiAlert v-if="m.state === 'returning'" variant="info">{{ t("migration.back.running", { from }) }}</UiAlert>
    <UiAlert v-if="m.state === 'returned'" variant="success" data-testid="migration-returned">{{ t("migration.back.done", { from, to }) }}</UiAlert>

    <!-- Step 4: the switch -->
    <section v-if="m.state === 'switching'" class="space-y-2" data-testid="migration-switching">
      <h2 class="text-lg font-semibold">{{ t("migration.switch.title") }}</h2>
      <p v-if="m.stopped_at" class="text-sm font-medium" data-testid="migration-stopped-for">{{ t("migration.switch.stoppedFor", { duration: stoppedFor }) }}</p>
      <UiAlert v-if="waitingPortainer" variant="warning" data-testid="migration-waiting-portainer">
        {{ t("migration.switch.waitingPortainer", { to }) }}
        <UiButton class="mt-2" size="sm" data-testid="migration-portainer-retry" @click="act(() => migrationsApi.portainerRetry(m!.id))">
          {{ t("migration.switch.portainerRetry") }}
        </UiButton>
      </UiAlert>
    </section>

    <!-- Step 3: the pre-copy -->
    <section v-if="m.state === 'precopying'" class="space-y-2" data-testid="migration-precopying">
      <h2 class="text-lg font-semibold">{{ t("migration.precopy.title") }}</h2>
      <p class="text-sm">{{ t("migration.precopy.running", { from }) }}</p>
    </section>
    <p v-if="m.precopy?.finished_at && showSwitch" class="text-sm" data-testid="migration-precopy-done">
      {{ t("migration.precopy.done", { at: when(m.precopy.finished_at) }) }}
      <template v-if="m.precopy.copy_time"> {{ t("migration.precopy.copyUsed", { date: when(m.precopy.copy_time) }) }}</template>
      <template v-if="m.precopy.hot"> ({{ t("migration.precopy.hotCopy") }})</template>
    </p>

    <!-- Steps 2 and 4: the checks -->
    <section v-if="showChecks" class="space-y-3" data-testid="migration-checks-section">
      <h2 class="text-lg font-semibold">{{ t("migration.checksTitle") }}</h2>
      <p v-if="m.state === 'switch_checking'" class="text-sm text-muted-foreground">{{ t("migration.switch.recheck") }}</p>
      <p v-if="m.checks_pending || m.state === 'checking' || m.state === 'switch_checking'" role="status" class="text-sm" data-testid="migration-checking">
        {{ t("migration.checking") }}
      </p>
      <p v-else-if="m.checked_at" class="text-xs text-muted-foreground">{{ t("migration.checkedAt", { at: when(m.checked_at) }) }}</p>
      <CheckList
        v-model:accepted="accepted"
        :rows="views"
        :readonly="!editable"
        :level-labels="levelLabels"
        :accept-label="t('migration.accept')"
        :changed-label="t('migration.changed')"
        testid="migration-checks"
      >
        <template #control="{ row }">
          <MacvlanPicker
            v-if="rowById.get(row.id)?.check === 'macvlan' && rowById.get(row.id)?.outcome === 'parent_missing' && can?.edit_choices"
            :items="macvlanItems(rowById.get(row.id)!)"
            :to="to"
            :choices="m.choices.macvlan_parents"
            :disabled="saving"
            @choose="chooseParent"
          />
          <LocalImages
            v-if="rowById.get(row.id)?.check === 'images' && rowById.get(row.id)?.outcome === 'copy'"
            :items="imageItems(rowById.get(row.id)!)"
          />
        </template>
      </CheckList>
      <UiAlert v-if="ready?.stale && !ready.pending && (can?.precopy || can?.switch)" variant="warning" data-testid="migration-stale">{{ t("migration.stale") }}</UiAlert>
    </section>

    <!-- The switch summary and confirmation -->
    <section v-if="showSwitch && can?.switch" class="space-y-3" data-testid="migration-switch">
      <h2 class="text-lg font-semibold">{{ t("migration.switch.summaryTitle") }}</h2>
      <ol class="list-decimal space-y-1 pl-5 text-sm" data-testid="migration-summary">
        <li v-for="line in summary" :key="`${line.key}-${line.params.network ?? ''}`">{{ t(line.key, line.params) }}</li>
      </ol>
    </section>

    <!-- What was created on the arrival node and stays there -->
    <section v-if="hasPrepared && (phase.stopped || m.state === 'rolled_back' || m.state === 'returned')" class="space-y-2 text-sm" data-testid="migration-prepared">
      <h2 class="text-lg font-semibold">{{ m.state === "returned" ? t("migration.back.left", { to }) : t("migration.prepared.title", { to }) }}</h2>
      <p v-if="m.state !== 'returned'">{{ t("migration.prepared.help", { to }) }}</p>
      <dl class="space-y-1">
        <div v-for="g in prepared" :key="g.kind">
          <dt class="text-muted-foreground">{{ t(`migration.prepared.kinds.${g.kind}`) }}</dt>
          <dd class="break-all">{{ g.items.join(", ") }}</dd>
        </div>
        <div v-if="m.prepared?.portainer_stack">
          <dd>{{ t("migration.prepared.portainerStack") }}</dd>
        </div>
      </dl>
    </section>

    <!-- Steps of the current stretch and the operations on the nodes -->
    <section v-if="showSteps" class="space-y-2">
      <h2 class="text-lg font-semibold">{{ t("migration.wizard.label") }}</h2>
      <ol class="space-y-1 text-sm" data-testid="migration-stretch-steps">
        <li v-for="s in m.steps" :key="s.name" class="flex flex-wrap items-center gap-2" :data-testid="`stretch-step-${s.name}`">
          <UiBadge :tone="stateLook(s.state).tone" :icon="stateLook(s.state).icon">{{ stepState(s.state) }}</UiBadge>
          {{ stepName(s.name) }}
          <span v-if="s.started_at && s.finished_at" class="text-muted-foreground">{{ duration(Date.parse(s.finished_at) - Date.parse(s.started_at)) }}</span>
          <span v-if="s.message" class="text-muted-foreground">{{ stepMessage(s.message) }}</span>
        </li>
      </ol>
      <RouterLink v-if="m.operation_id" :to="{ name: 'operation', params: { id: m.operation_id } }" class="inline-block text-sm text-primary hover:underline" data-testid="migration-operation">
        {{ t("restore.links.operation") }}
      </RouterLink>
    </section>
    <section v-if="m.children.length" class="space-y-2">
      <h2 class="text-lg font-semibold">{{ t("migration.children.title") }}</h2>
      <ul class="space-y-2 text-sm" data-testid="migration-children">
        <li v-for="c in m.children" :key="c.id" class="space-y-1" :data-testid="`migration-child-${c.id}`">
          <span class="flex flex-wrap items-center gap-2">
            <UiBadge :tone="stateLook(c.state).tone" :icon="stateLook(c.state).icon">{{ t(`activity.states.${c.state}`) }}</UiBadge>
            <RouterLink :to="{ name: 'operation', params: { id: c.id } }" class="text-primary hover:underline">{{ childName(c) }}</RouterLink>
            <span v-if="c.step" class="text-muted-foreground">{{ stepName(c.step) }}</span>
            <span v-if="c.failure_reason" class="text-danger-ink">{{ failureText(c.failure_reason) }}</span>
            <UiButton
              v-if="c.state === 'unknown' && auth.isAdmin"
              size="sm"
              variant="secondary"
              :data-testid="`migration-child-close-${c.id}`"
              @click="childToClose = c; openDialog('closeChild')"
            >
              {{ t("migration.children.closeUnknown") }}
            </UiButton>
          </span>
          <span v-if="c.state === 'running' && percent(c) !== null" class="flex items-center gap-2">
            <span
              role="progressbar"
              :aria-valuenow="percent(c)!"
              aria-valuemin="0"
              aria-valuemax="100"
              :aria-label="t('migration.precopy.progressLabel', { name: childName(c) })"
              class="h-2 w-full max-w-xs overflow-hidden rounded-full bg-muted"
            >
              <span class="block h-full bg-primary motion-reduce:transition-none" :style="{ width: `${percent(c)}%` }" />
            </span>
            <span>{{ t("migration.precopy.progress", { percent: percent(c)! }) }}</span>
          </span>
        </li>
      </ul>
    </section>

    <section v-if="m.retry_of || m.expires_at" class="space-y-1 text-xs text-muted-foreground">
      <p v-if="m.retry_of">
        <RouterLink :to="{ name: 'migration', params: { id: m.retry_of } }" class="text-primary hover:underline">{{ t("migration.record.retryOf") }}</RouterLink>
      </p>
      <p v-if="m.expires_at && !phase.stopped">{{ t("migration.record.expires", { date: when(m.expires_at) }) }}</p>
    </section>

    <!-- Actions (administrators): the danger ones last, full width on a phone -->
    <section v-if="can" class="space-y-2" data-testid="migration-actions">
      <UiAlert v-if="startRefused" variant="warning" data-testid="migration-start-refused">{{ startRefused }}</UiAlert>
      <p v-if="m.state === 'rollback_failed' && !can.start_origin" class="text-sm text-warning-ink" id="start-origin-reason" data-testid="migration-wait-arrival">
        {{ t("migration.rollback.waitArrival", { to }) }}
      </p>
      <ul v-if="(can.precopy || can.switch) && blockers.length" id="migration-blockers" class="list-disc pl-5 text-sm text-muted-foreground" data-testid="migration-blockers">
        <li v-for="b in blockers" :key="b">{{ b }}</li>
      </ul>
      <div class="flex flex-col gap-2 sm:flex-row sm:flex-wrap">
        <UiButton v-if="can.check" variant="secondary" data-testid="migration-check-again" @click="act(() => migrationsApi.check(m!.id))">
          {{ t("migration.checkAgain") }}
        </UiButton>
        <UiButton
          v-if="can.precopy"
          :variant="showSwitch ? 'secondary' : 'primary'"
          :disabled="!ready?.ok"
          :aria-describedby="!ready?.ok ? 'migration-blockers' : undefined"
          data-testid="migration-precopy"
          @click="openDialog('precopy')"
        >
          {{ m.precopy ? t("migration.precopy.again") : t("migration.precopy.start") }}
        </UiButton>
        <UiButton v-if="can.retry_cleanup" data-testid="migration-retry-cleanup" @click="act(() => migrationsApi.retryCleanup(m!.id))">{{ t("migration.retryCleanup") }}</UiButton>
        <UiButton v-if="can.retry" data-testid="migration-retry" @click="retry">{{ t("migration.retry") }}</UiButton>
        <UiButton v-if="can.confirm" data-testid="migration-confirm" @click="openDialog('confirm')">{{ t("migration.confirm.action", { from }) }}</UiButton>
        <UiButton v-if="can.return" variant="secondary" data-testid="migration-return" @click="copyFirst = true; openDialog('return')">{{ t("migration.back.action", { from }) }}</UiButton>
        <UiButton v-if="can.cancel" variant="secondary" data-testid="migration-cancel" @click="openDialog('cancel')">{{ m.state === "precopying" ? t("migration.precopy.cancel") : t("migration.cancel") }}</UiButton>
        <UiButton v-if="can.remove_prepared" variant="danger" data-testid="migration-remove-prepared" @click="openDialog('removePrepared')">
          {{ m.state === "returned" ? t("migration.back.remove", { to }) : t("migration.prepared.remove", { to }) }}
        </UiButton>
        <UiButton v-if="can.close" variant="danger" data-testid="migration-close" @click="openDialog('close')">{{ t("migration.close.action") }}</UiButton>
        <UiButton v-if="can.arrival_stop" variant="secondary" data-testid="migration-arrival-stop" @click="act(() => migrationsApi.arrivalStop(m!.id))">
          {{ t("migration.rollback.arrivalStop", { to }) }}
        </UiButton>
        <UiButton
          v-if="m.state === 'rollback_failed'"
          variant="danger"
          :disabled="!can.start_origin"
          :aria-describedby="!can.start_origin ? 'start-origin-reason' : undefined"
          data-testid="migration-start-origin"
          @click="openDialog('startOrigin')"
        >
          {{ t("migration.rollback.startOrigin", { from }) }}
        </UiButton>
        <UiButton
          v-if="can.switch"
          variant="danger"
          :disabled="!ready?.ok"
          :aria-describedby="!ready?.ok ? 'migration-blockers' : undefined"
          data-testid="migration-switch-start"
          @click="openDialog('switch')"
        >
          {{ t("migration.switch.start", { to }) }}
        </UiButton>
      </div>
    </section>

    <!-- Dialogs -->
    <MigrationActionDialog
      v-model:open="opens.precopy"
      :title="t('migration.precopy.confirmTitle')"
      :description="t('migration.precopy.confirm', { from, to })"
      :confirm-label="t('migration.precopy.start')"
      :stack="stack"
      :action="doPrecopy"
      testid="dialog-precopy"
    >
      <p v-if="hasDatabaseNone">{{ t("migration.precopy.confirmDatabase") }}</p>
    </MigrationActionDialog>
    <MigrationActionDialog
      v-model:open="opens.switch"
      :title="t('migration.switch.start', { to })"
      :description="t('migration.switch.summaryTitle')"
      :confirm-label="t('migration.switch.start', { to })"
      :stack="stack"
      :action="doSwitch"
      typed-name
      step-up
      :step-up-summary="t('migration.switch.stepUp', { stack, from, to })"
      danger
      testid="dialog-switch"
    >
      <ol class="list-decimal space-y-1 pl-5">
        <li v-for="line in summary" :key="`${line.key}-${line.params.network ?? ''}`">{{ t(line.key, line.params) }}</li>
      </ol>
    </MigrationActionDialog>
    <MigrationActionDialog
      v-model:open="opens.cancel"
      :title="t('migration.cancelTitle')"
      :description="m.state === 'switching' ? t('migration.cancelSwitchIntro', { from, to }) : t('migration.cancelIntro', { from, to })"
      :confirm-label="t('migration.cancel')"
      :stack="stack"
      :action="doCancel"
      testid="dialog-cancel"
    />
    <MigrationActionDialog
      v-model:open="opens.confirm"
      :title="t('migration.confirm.action', { from })"
      :description="t('migration.confirm.intro', { from })"
      :confirm-label="t('migration.confirm.action', { from })"
      :stack="stack"
      :action="doConfirm"
      typed-name
      step-up
      :step-up-summary="t('migration.confirm.stepUp', { stack, from })"
      danger
      testid="dialog-confirm"
    >
      <ul v-if="m.left" class="list-disc pl-5">
        <li>{{ t("migration.confirm.portainer") }}</li>
        <li>{{ t("migration.confirm.networks") }}</li>
        <li v-for="c in m.left.containers" :key="`c-${c}`" class="break-all">{{ c }}</li>
        <li v-for="v in m.left.volumes" :key="`v-${v.name}`" class="break-all">{{ v.name }}</li>
      </ul>
      <p>{{ t("migration.confirm.binds") }}</p>
    </MigrationActionDialog>
    <MigrationActionDialog
      v-model:open="opens.return"
      :title="t('migration.back.action', { from })"
      :description="t('migration.back.intro', { from, to, date: when(m.switched_at) })"
      :confirm-label="t('migration.back.action', { from })"
      :stack="stack"
      :action="doReturn"
      typed-name
      step-up
      :step-up-summary="t('migration.back.stepUp', { stack, from, to })"
      danger
      testid="dialog-return"
    >
      <label class="flex min-h-11 items-center gap-2 sm:min-h-0">
        <input v-model="copyFirst" type="checkbox" data-testid="return-copy-first" />
        {{ t("migration.back.copyFirst", { to }) }}
      </label>
      <p data-testid="return-copy-text">{{ copyFirst ? t("migration.back.copyFirstOn", { from, to }) : t("migration.back.copyFirstOff", { from, to }) }}</p>
    </MigrationActionDialog>
    <MigrationActionDialog
      v-model:open="opens.close"
      :title="t('migration.close.action')"
      :description="t('migration.close.intro', { from })"
      :confirm-label="t('migration.close.action')"
      :stack="stack"
      :action="doClose"
      typed-name
      step-up
      :step-up-summary="t('migration.close.stepUp', { stack, from })"
      danger
      testid="dialog-close"
    />
    <MigrationActionDialog
      v-model:open="opens.startOrigin"
      :title="t('migration.rollback.startOrigin', { from })"
      :description="t('migration.rollback.failed', { from })"
      :confirm-label="t('migration.rollback.startOrigin', { from })"
      :stack="stack"
      :action="doStartOrigin"
      typed-name
      step-up
      :step-up-summary="t('migration.rollback.startOriginStepUp', { stack, from })"
      danger
      testid="dialog-start-origin"
    />
    <MigrationActionDialog
      v-model:open="opens.removePrepared"
      :title="m.state === 'returned' ? t('migration.back.remove', { to }) : t('migration.prepared.remove', { to })"
      :description="t('migration.prepared.removeIntro', { from, to })"
      :confirm-label="m.state === 'returned' ? t('migration.back.remove', { to }) : t('migration.prepared.remove', { to })"
      :stack="stack"
      :action="doRemovePrepared"
      typed-name
      :step-up="removeNeedsStepUp"
      :step-up-summary="t('migration.back.removeStepUp', { stack, to })"
      danger
      testid="dialog-remove-prepared"
    />
    <MigrationActionDialog
      v-model:open="opens.closeChild"
      :title="t('migration.children.closeUnknown')"
      :description="childToClose ? childName(childToClose) : ''"
      :confirm-label="t('migration.children.closeUnknown')"
      :stack="stack"
      :action="doCloseChild"
      typed-name
      step-up
      :step-up-summary="t('migration.children.closeStepUp', { stack })"
      danger
      testid="dialog-close-child"
    />
  </section>
  <UiAlert v-else-if="notFound" variant="warning" data-testid="migration-not-found">{{ t("errors.notFound") }}</UiAlert>
  <UiAlert v-else-if="error" variant="error">{{ error }}</UiAlert>
  <p v-else role="status" class="text-sm text-muted-foreground">{{ t("common.loading") }}</p>
</template>
