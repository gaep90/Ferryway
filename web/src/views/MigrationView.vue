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
import GitUpdates from "@/components/migration/GitUpdates.vue";
import LocalImages from "@/components/migration/LocalImages.vue";
import MacvlanPicker from "@/components/migration/MacvlanPicker.vue";
import MigrationActionDialog from "@/components/migration/MigrationActionDialog.vue";
import MigrationActions, { type DialogName, type DirectAction } from "@/components/migration/MigrationActions.vue";
import MigrationStatus from "@/components/migration/MigrationStatus.vue";
import MigrationSteps from "@/components/migration/MigrationSteps.vue";
import ObjectGroups, { type ObjectGroup } from "@/components/migration/ObjectGroups.vue";
import ProxyReminder from "@/components/migration/ProxyReminder.vue";
import CheckList from "@/components/restore/CheckList.vue";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiBadge from "@/components/ui/UiBadge.vue";
import UiButton from "@/components/ui/UiButton.vue";
import { useLocale } from "@/i18n";
import { stateLook, stepTexts, typeKey } from "@/lib/activity";
import { errorKey } from "@/lib/errors";
import { formatBytes, formatDateTime, formatDuration } from "@/lib/format";
import {
  childFailureKeys,
  childState,
  failureKey,
  imageItems,
  isLive,
  keyName,
  KEPT_REASONS,
  macvlanItems,
  migrationsApi,
  OBJECT_KINDS,
  phaseOf,
  readiness,
  rowId,
  rowKey,
  rowParams,
  shownSteps,
  sortRows,
  stateTone,
  stepNameKeys,
  summaryLines,
  copyIsOld,
  waitingLong,
  type MigrationCheckRow,
  type MigrationChild,
  type MigrationDetail,
} from "@/lib/migrations";
import { statusOf } from "@/lib/migrationStatus";
import type { CheckRowView } from "@/lib/restores";
import { usePolling } from "@/lib/polling";
import { restoresApi, runningAgain, type StackClaim } from "@/lib/restores";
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
let arrived = false;

// After an action of the user the page changes under the button that was pressed: when the
// focus was lost with it, it goes to the title of the panel that says what happens now.
const panel = ref<InstanceType<typeof MigrationStatus> | null>(null);
function focusStatus() {
  // The dialog gives the focus back a moment after it closes.
  setTimeout(() => {
    const at = document.activeElement;
    if (!at || at === document.body || (at as HTMLButtonElement).disabled) panel.value?.focus();
  }, 50);
}
/** What the migration left on a node, once the stack has moved. The central stops it when it runs. */
const claims = ref<StackClaim[]>([]);
async function loadClaims(detail: MigrationDetail) {
  if (!["pending_confirmation", "cleaning", "closed", "returned"].includes(detail.state)) {
    claims.value = [];
    return;
  }
  // Without an answer the last one stays: the alert of the central says it too.
  const answer = await restoresApi.claims(detail.stack_id, { background: true }).catch(() => null);
  if (answer && m.value?.id === detail.id) claims.value = answer.claims.filter((c) => c.kind === "remnant" && c.migration_id === detail.id);
}
const { refresh } = usePolling(async ({ background }) => {
  // Every 2 s while something runs; every 10 s otherwise.
  if (m.value && !isLive(m.value) && !force && Date.now() - lastFetch < 10_000) return;
  force = false;
  try {
    m.value = await migrationsApi.get(id.value, { background });
    lastFetch = Date.now();
    now.value = Date.now();
    error.value = "";
    void loadClaims(m.value);
    if (!arrived) {
      arrived = true;
      // From "choose the arrival node": the button that led here is gone, the wizard goes on.
      if (String((window.history.state as { back?: string } | null)?.back ?? "").endsWith("/migrate")) focusStatus();
    }
  } catch (err) {
    if (err instanceof ApiError && err.status === 404) notFound.value = true;
    else error.value = t(errorKey(err, "migration"));
  }
}, 2000);
watch(id, () => {
  m.value = null;
  claims.value = [];
  notFound.value = false;
  changedAtSwitch.value = false;
  force = true;
  void refresh();
});

// The downtime counter of the switch: the page clock, once a second, never announced.
const clock = setInterval(() => {
  if (m.value?.stopped_at && ["switching", "rolling_back"].includes(m.value.state)) now.value = Date.now();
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

const names = ctx;
const fmt = { date: when, duration };

// Changes of state are announced politely; the focus does not move for them (the user may be
// reading or typing).
watch(
  () => m.value?.state,
  (next, before) => {
    if (!m.value || !next || before === undefined || next === before) return;
    const title = statusOf(m.value, names.value, fmt, now.value).title;
    announce.value = t("migration.announce", { n: phase.value.step, name: t(title.key, title.params ?? {}) });
  },
);

// ---- checks --------------------------------------------------------------------------------
const rows = computed<MigrationCheckRow[]>(() => (m.value ? sortRows(m.value.checks) : []));
// A refusal shown after an action goes once its cause is gone: no red row left, or the state moved.
watch(m, (next) => {
  if (!next) return;
  if (!next.checks.some((r) => r.level === "red") || !["precopied", "switch_checking", "rolled_back"].includes(next.state)) changedAtSwitch.value = false;
  if (next.state !== "rollback_failed" && !next.can.start_origin) startRefused.value = "";
});
const rowById = computed(() => new Map(rows.value.map((r) => [rowId(r), r])));
function rowText(r: MigrationCheckRow, params: Record<string, string | number>): string {
  // The check itself could not run on a node (the central gives the node's part and why).
  if (r.check === "nodes" && r.outcome === "unreachable" && typeof r.params.failure === "string") {
    return t("migration.checkNotRun", { ...params, reason: childFailure(r.params.failure) });
  }
  if (r.check === "disk" && r.outcome === "unknown" && params.items) return t("migration.diskNotMeasured", params);
  if (r.check === "recreate" && ["portainer_new_stack", "leaves_portainer"].includes(r.outcome) && params.items) {
    return `${t(rowKey(r), params)} ${t("migration.portainerLost.list", params)}`;
  }
  return te(rowKey(r)) ? t(rowKey(r), params) : `${r.check}: ${r.outcome}`;
}
const views = computed<CheckRowView[]>(() =>
  rows.value.map((r) => {
    const params = rowParams(r, ctx.value, { bytes, date: (s) => when(s), t });
    if (r.check === "recreate" && r.outcome === "agent_route" && te(`restore.routeReasons.${params.reason}`)) {
      params.reason = t(`restore.routeReasons.${params.reason}`);
    }
    return {
      id: rowId(r),
      level: r.level,
      text: rowText(r, params),
      changed: r.changed,
      acceptLabel: r.check === "images" && r.outcome === "copy" ? t("migration.imagesAccept", { to: to.value }) : undefined,
    };
  }),
);
/** Rows to read and act on, and the ones that are fine (folded: they need nothing). */
const openViews = computed(() => views.value.filter((v) => v.level !== "green"));
const greenViews = computed(() => views.value.filter((v) => v.level === "green"));
const levelLabels = computed(() => ({
  red: t("migration.checkLevels.red"),
  yellow: t("migration.checkLevels.yellow"),
  green: t("migration.checkLevels.green"),
}));
const ready = computed(() => (m.value ? readiness(m.value, now.value) : null));
/** States where the checks are what the user works on; elsewhere they are a record, folded. */
const checksOpen = computed(() => ["checking", "ready", "precopied", "switch_checking", "rolled_back"].includes(state.value));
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
/** A network whose interface the user chose: the choice can be taken back, also when the central
 * refused it (`parent_busy`), and the central then offers the interfaces again. */
function chosenNetworks(id: string): string[] {
  const r = rowById.value.get(id);
  if (!r || r.check !== "macvlan" || r.outcome === "parent_missing" || r.outcome === "addresses_kept") return [];
  return macvlanItems(r)
    .map((i) => i.network)
    .filter((n) => m.value?.choices.macvlan_parents[n]);
}
/** The pre-copy already created it on that interface: another choice would find it there. */
const alreadyCreated = (network: string) => Boolean(m.value?.prepared?.networks.includes(network));
function forgetParent(network: string) {
  if (!m.value) return;
  void patch({ macvlan_parents: Object.fromEntries(Object.entries(m.value.choices.macvlan_parents).filter(([n]) => n !== network)) });
}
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
  focusStatus();
}
function run(action: DirectAction) {
  if (action === "retry") return void retry();
  const calls = { check: migrationsApi.check, retryCleanup: migrationsApi.retryCleanup, arrivalStop: migrationsApi.arrivalStop };
  void act(() => calls[action](mid()));
}

// ---- dialogs -------------------------------------------------------------------------------
// Each dialog keeps its own open state so that its step-up dialog outlives it.
const opens = ref<Record<DialogName, boolean>>({
  precopy: false,
  switch: false,
  cancel: false,
  confirm: false,
  return: false,
  returnLost: false,
  close: false,
  startNew: false,
  startOrigin: false,
  startOriginLost: false,
  removePrepared: false,
  closeChild: false,
});
function openDialog(name: DialogName) {
  if (name === "return") copyFirst.value = true;
  opens.value[name] = true;
}
const copyFirst = ref(true);
/** An earlier return wrote only part of the data on the old node: the next must bring them all. */
const dataPartial = computed(() => m.value?.origin_data === "partial");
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
async function doReturnLost(name: string, code?: string) {
  await migrationsApi.returnLost(mid(), name, code ?? "");
  await reload();
}
async function doStartNew(name: string, code?: string) {
  await migrationsApi.startNew(mid(), name, code ?? "");
  await reload();
}
async function doStartOriginLost(name: string, code?: string) {
  await migrationsApi.startOriginLost(mid(), name, code ?? "");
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
function failureText(code: string | null | undefined, step?: string | null): string {
  if (!code) return "";
  const key = failureKey(code, step);
  return te(key) ? t(key, ctx.value) : t("migration.failures.other", { code });
}
/** Why one operation on a node failed. */
function childFailure(code: string): string {
  const key = childFailureKeys(code).find((k) => te(k));
  return key ? t(key, ctx.value) : t("migration.childFailures.other", { code });
}
function stepName(name: string): string {
  const key = stepNameKeys(name, m.value?.steps ?? [], m.value?.route).find((k) => te(k));
  return key ? t(key) : name;
}
function stepState(s: string): string {
  const key = `migration.stepStates.${s}`;
  return te(key) ? t(key) : s;
}
/** A step's message: a failure of the migration in the migration's own words, else as Activity
 * says it. */
function stepMessage(step: string, message: string | null): string {
  if (!message) return "";
  if (te(failureKey(message, step))) return failureText(message, step);
  return stepTexts(message)
    .map((p) => {
      if (p.kind === "step") return t(`activity.steps.messages.${p.key}`, { value: p.value });
      return p.kind === "reason" ? t(`activity.reasons.${p.key}`) : p.text;
    })
    .join(" ");
}
function childName(c: MigrationChild): string {
  const key = typeKey(c.type);
  return key ? t(key) : c.type;
}
const nodeOf = (c: MigrationChild): string => (c.node_id === m.value?.from_node_id ? from.value : c.node_id === m.value?.to_node_id ? to.value : "");
function percent(c: MigrationChild): number | null {
  const p = c.progress;
  if (!p) return null;
  if (p.percent >= 0) return Math.min(100, Math.round(p.percent));
  return p.total_bytes > 0 ? Math.min(100, Math.round((p.bytes_done / p.total_bytes) * 100)) : null;
}
const summary = computed(() => (m.value ? summaryLines(m.value, { ...ctx.value, date: (s) => when(s), duration }, now.value) : []));
/** The summary's last lines are what is guaranteed, not steps. */
const PROMISES = ["keepOld", "rollback", "maxDowntime"];
const isPromise = (key: string) => PROMISES.includes(key.split(".").pop() ?? "");
const copyOld = computed(() => Boolean(m.value && copyIsOld(m.value, now.value)));
/** What makes the stop longer than usual: said again in the dialog that starts the switch. */
const isLongCopy = (key: string) => /\.finalCopy(Old|All\w*)$/.test(key);
const hasDatabase = computed(() => rows.value.some((r) => r.check === "copy_source" && r.outcome.startsWith("database_")));
const hasDatabaseNone = computed(() => Boolean(rowById.value.get("copy_source.database_none")));
const precopyDone = computed(() => {
  const p = m.value?.precopy;
  if (!p?.finished_at) return "";
  const parts = [t("migration.precopy.done", { at: when(p.finished_at) })];
  if (p.copy_time) parts.push(t(p.hot ? "migration.precopy.hotCopyUsed" : "migration.precopy.copyUsed", { date: when(p.copy_time) }));
  if (p.duration_ms) parts.push(t("migration.precopy.took", { duration: duration(p.duration_ms) }));
  return parts.join(" ");
});
const waitingPortainer = computed(() => Boolean(can.value?.portainer_retry));

const runsAgain = computed(() => claims.value.map((c) => ({ id: c.id, node: c.node_name ?? "", items: runningAgain(c).join(", ") })).filter((c) => c.items));
const stoppedAgain = computed(() => claims.value.filter((c) => c.stopped_at && !runningAgain(c).length));

const plain = (list: string[]) => list.map((name) => ({ name }));
const group = (kind: ObjectGroup["kind"], items: ObjectGroup["items"]): ObjectGroup[] => (items.length ? [{ kind, items }] : []);
const prepared = computed<ObjectGroup[]>(() => {
  const p = m.value?.prepared;
  if (!p) return [];
  return [
    ...group("containers", p.containers.map((key) => ({ name: t("migration.items.stack", { name: keyName(key) }) }))),
    ...group("volumes", plain(p.volumes)),
    ...group("networks", plain(p.networks)),
    ...group("images", plain(p.images)),
    ...group("binds", plain(p.binds)),
  ];
});
/** Why the last "remove what was left" did not succeed: it fails after it was accepted. */
const removeFailed = computed(() => {
  const last = m.value?.children.filter((c) => c.type === "stack.remove" && c.node_id === m.value?.to_node_id).at(-1);
  return last?.state === "failed" && last.failure_reason ? childFailure(last.failure_reason) : "";
});
const hasPrepared = computed(() => prepared.value.length > 0 || Boolean(m.value?.prepared?.portainer_stack));
const showPrepared = computed(() => hasPrepared.value && (phase.value.stopped || ["rolled_back", "returned"].includes(state.value)));
/** What the confirmation removes from the old node, and what it leaves there. */
const leftGroups = computed<ObjectGroup[]>(() => {
  const l = m.value?.left;
  if (!l) return [];
  return [
    ...group("containers", plain(l.containers)),
    ...group("volumes", l.volumes.map((v) => ({ name: v.name, note: v.size === null ? undefined : `(${bytes(v.size)})` }))),
  ];
});
const leftBinds = computed<ObjectGroup[]>(() => group("binds", plain(m.value?.left?.binds ?? [])));
const kept = computed(() =>
  (m.value?.left?.kept ?? []).map((k) => ({
    key: `${k.kind}-${k.name}`,
    name: k.name,
    kind: (OBJECT_KINDS as readonly string[]).includes(k.kind) ? t(`migration.kinds.${k.kind}`) : t("migration.kinds.other"),
    reason: (KEPT_REASONS as readonly string[]).includes(k.reason ?? "") ? t(`migration.keptReasons.${k.reason}`) : "",
  })),
);
const stretch = computed(() => (m.value ? shownSteps(m.value) : []));
const live = computed(() => isLive(m.value));
const unknownChild = computed(() => m.value?.children.find((c) => c.state === "unknown") ?? null);
const showSwitch = computed(() => ["precopied", "switch_checking", "rolled_back"].includes(state.value));
/** The steps are open while something runs and where they show what went wrong. */
const stepsOpen = computed(() => live.value || Boolean(unknownChild.value) || ["failed", "rolled_back", "rollback_failed"].includes(state.value) || Boolean(m.value?.failure_reason && state.value === "cleaning"));
/** The actions come after the checks where the user works on them, else in the first panel. */
const actionsBelow = computed(() => ["ready", "precopied", "rolled_back"].includes(state.value) && !can.value?.start_origin);
const actionProps = computed(() => ({ migration: m.value!, can: can.value!, ready: ready.value, names: names.value }));
const hasActions = computed(() => Boolean(can.value) && (state.value === "rollback_failed" || Object.entries(can.value ?? {}).some(([k, v]) => v && !["edit_choices", "portainer_retry"].includes(k))));
const badge = computed(() => {
  if (live.value) return stateLook("running").icon;
  if (["rolled_back", "cancelled"].includes(state.value)) return stateLook("cancelled").icon;
  const tone = stateTone(state.value, m.value?.failure_reason);
  return stateLook(tone === "success" ? "done" : tone === "danger" ? "failed" : "pending").icon;
});
</script>

<template>
  <section v-if="m" class="mx-auto max-w-4xl space-y-6" data-testid="migration-view" :data-state="m.state">
    <header class="flex items-center gap-6">
      <div class="min-w-0 flex-1 space-y-2">
        <h1 class="text-2xl font-semibold break-words" data-testid="migration-title">{{ t("migration.pageTitle", { stack }) }}</h1>
        <p class="flex flex-wrap items-center gap-2 text-sm">
          <span class="break-words">{{ t("migration.fromTo", names) }}</span>
          <UiBadge :tone="stateTone(m.state, m.failure_reason)" :icon="badge" data-testid="migration-state">{{ t(`migration.states.${m.state}`) }}</UiBadge>
          <RouterLink :to="{ name: 'stack', params: { id: m.stack_id } }" class="text-primary hover:underline" data-testid="migration-stack">{{ t("migration.result.stackLink") }}</RouterLink>
        </p>
        <MigrationSteps :step="phase.step" :stopped="phase.stopped" :finished="m.state === 'closed'" />
      </div>
      <BrandIllustration name="migration" class="hidden w-40 shrink-0 md:block" />
    </header>
    <p class="sr-only" role="status" aria-live="polite" data-testid="migration-announce">{{ announce }}</p>

    <UiAlert v-if="error" variant="error" data-testid="migration-error">{{ error }}</UiAlert>
    <UiAlert v-if="!auth.isAdmin" variant="info">{{ t("migration.observerNote") }}</UiAlert>
    <UiAlert v-if="changedAtSwitch" variant="error" data-testid="migration-changed">{{ t("migration.switch.changedAlert", names) }}</UiAlert>
    <UiAlert v-if="startRefused" variant="warning" data-testid="migration-start-refused">{{ startRefused }}</UiAlert>

    <MigrationStatus ref="panel" :migration="m" :names="names" :fmt="fmt" :now="now" :live="live" :admin="auth.isAdmin">
      <p v-if="m.state === 'precopied' && precopyDone" class="text-muted-foreground" data-testid="migration-precopy-done">{{ precopyDone }}</p>
      <p v-if="m.state === 'precopied' && can?.switch && copyOld" data-testid="migration-copy-old">{{ t(hasDatabase ? "migration.switch.shorterDatabase" : "migration.switch.shorter") }}</p>
      <div v-if="waitingPortainer" class="space-y-2 rounded-lg border border-warning-line bg-warning-soft p-3 text-warning-ink" data-testid="migration-waiting-portainer">
        <p>{{ m.state === "cleaning" ? t("migration.confirm.waitingPortainer", names) : t("migration.switch.waitingPortainer", names) }}</p>
        <UiButton size="sm" variant="secondary" data-testid="migration-portainer-retry" @click="act(() => migrationsApi.portainerRetry(m!.id))">
          {{ t("migration.switch.portainerRetry") }}
        </UiButton>
      </div>
      <p v-if="m.state === 'closed' && m.confirmed_at" class="text-muted-foreground" data-testid="migration-confirmed">
        {{ t("migration.record.confirmed", { date: when(m.confirmed_at) }) }}
      </p>
      <p v-if="m.expires_at && !phase.stopped" class="text-xs text-muted-foreground" data-testid="migration-expires">{{ t("migration.record.expires", { date: when(m.expires_at) }) }}</p>
      <template v-if="can && !actionsBelow && hasActions" #actions>
        <MigrationActions v-bind="actionProps" @open="openDialog" @run="run" />
      </template>
    </MigrationStatus>

    <GitUpdates :updates="m.updates" :admin="auth.isAdmin && !waitingPortainer" @retry="act(() => migrationsApi.portainerRetry(m!.id))" />
    <UiAlert v-for="c in runsAgain" :key="c.id" variant="warning" data-testid="migration-old-running">{{ t("migration.old.running", { node: c.node, items: c.items }) }}</UiAlert>
    <UiAlert v-for="c in stoppedAgain" :key="c.id" variant="info" data-testid="migration-old-stopped">{{ t("migration.old.stoppedAgain", { node: c.node_name ?? "", date: when(c.stopped_at) }) }}</UiAlert>
    <UiAlert v-if="unknownChild" variant="warning" data-testid="migration-unknown">
      <p>{{ t("migration.children.unknown", { name: childName(unknownChild), node: nodeOf(unknownChild) }) }}</p>
    </UiAlert>
    <!-- A return or a clean-up that was refused or stopped leaves the migration waiting. -->
    <UiAlert v-if="m.state === 'pending_confirmation' && m.failure_reason && m.arrival_healthy !== false" variant="warning" data-testid="migration-failure">
      {{ t("migration.lastAttempt", { reason: failureText(m.failure_reason, m.failure_step) }) }}
    </UiAlert>
    <UiAlert v-if="waitingLong(m)" variant="warning" data-testid="migration-waiting-long">{{ t("migration.waitingLong", { days: m.waiting_days ?? 0 }) }}</UiAlert>

    <!-- Step 5: what to change around the stack, and the old copy -->
    <section v-if="phase.step === 5 && m.switched_at && ['pending_confirmation', 'cleaning', 'closed'].includes(m.state)" class="space-y-6" data-testid="migration-result">
      <ProxyReminder :migration="m" :from="from" :to="to" />
      <section v-if="m.left && m.state !== 'closed'" class="space-y-3 text-sm" data-testid="migration-left">
        <h2 class="text-lg font-semibold">{{ t("migration.old.title", names) }}</h2>
        <p>{{ m.state === "cleaning" ? t("migration.old.helpCleaning") : t("migration.old.help") }}</p>
        <ObjectGroups :groups="[...leftGroups, ...leftBinds]" />
      </section>
      <section v-if="kept.length" class="space-y-2 text-sm" data-testid="migration-kept">
        <h2 class="text-lg font-semibold">{{ t("migration.old.kept", names) }}</h2>
        <p>{{ t("migration.old.keptHelp") }}</p>
        <ul class="list-disc space-y-0.5 pl-5">
          <li v-for="k in kept" :key="k.key">
            <span class="break-all">{{ t("migration.old.keptItem", { name: k.name, kind: k.kind }) }}</span>
            <span v-if="k.reason" class="ml-1 text-muted-foreground">{{ k.reason }}</span>
          </li>
        </ul>
      </section>
    </section>

    <!-- Steps 2 and 4: the checks -->
    <section v-if="showChecks && checksOpen" class="space-y-3" data-testid="migration-checks-section">
      <div>
        <h2 class="text-lg font-semibold">{{ t("migration.checksTitle") }}</h2>
        <p v-if="m.checks_pending || m.state === 'checking' || m.state === 'switch_checking'" role="status" class="text-sm" data-testid="migration-checking">{{ t("migration.checking") }}</p>
        <p v-else-if="m.checked_at" class="text-xs text-muted-foreground">{{ t("migration.checkedAt", { at: when(m.checked_at) }) }}</p>
      </div>
      <CheckList
        v-if="openViews.length"
        v-model:accepted="accepted"
        :rows="openViews"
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
          <template v-if="can?.edit_choices">
            <template v-for="n in chosenNetworks(row.id)" :key="n">
              <p v-if="alreadyCreated(n)" class="text-xs text-muted-foreground" :data-testid="`macvlan-created-${n}`">{{ t("migration.macvlanCreated", { network: n, to }) }}</p>
              <UiButton v-else size="sm" variant="secondary" :disabled="saving" :data-testid="`macvlan-change-${n}`" @click="forgetParent(n)">
                {{ t("migration.macvlanChange", { network: n }) }}
              </UiButton>
            </template>
          </template>
          <LocalImages
            v-if="rowById.get(row.id)?.check === 'images' && rowById.get(row.id)?.outcome === 'copy'"
            :items="imageItems(rowById.get(row.id)!)"
          />
        </template>
      </CheckList>
      <details v-if="greenViews.length" class="rounded-lg border border-border px-3 py-2 text-sm" :open="!openViews.length" data-testid="migration-checks-ok">
        <summary class="cursor-pointer py-1 font-medium">{{ t("migration.checksOk", { n: greenViews.length }) }}</summary>
        <CheckList :accepted="[]" class="mt-2" :rows="greenViews" readonly :level-labels="levelLabels" testid="migration-checks-green">
          <template #control="{ row }">
            <LocalImages
              v-if="rowById.get(row.id)?.check === 'images' && rowById.get(row.id)?.outcome === 'copy'"
              :items="imageItems(rowById.get(row.id)!)"
            />
            <template v-if="can?.edit_choices">
              <template v-for="n in chosenNetworks(row.id)" :key="n">
                <p v-if="alreadyCreated(n)" class="text-xs text-muted-foreground" :data-testid="`macvlan-created-${n}`">{{ t("migration.macvlanCreated", { network: n, to }) }}</p>
                <UiButton v-else size="sm" variant="secondary" :disabled="saving" :data-testid="`macvlan-change-${n}`" @click="forgetParent(n)">
                  {{ t("migration.macvlanChange", { network: n }) }}
                </UiButton>
              </template>
            </template>
          </template>
        </CheckList>
      </details>
    </section>

    <!-- Before the switch: what will happen, in order -->
    <section v-if="showSwitch && can?.switch" class="space-y-3 text-sm" data-testid="migration-summary">
      <h2 class="text-lg font-semibold">{{ t("migration.switch.summaryTitle", names) }}</h2>
      <ol class="list-decimal space-y-1 pl-5">
        <li v-for="line in summary.filter((l) => !isPromise(l.key))" :key="`${line.key}-${line.params.network ?? ''}`">{{ t(line.key, line.params) }}</li>
      </ol>
      <ul class="list-disc space-y-1 pl-5">
        <li v-for="line in summary.filter((l) => isPromise(l.key))" :key="line.key">{{ t(line.key, line.params) }}</li>
      </ul>
    </section>

    <MigrationActions v-if="can && actionsBelow" v-bind="actionProps" @open="openDialog" @run="run" />

    <!-- What was created on the arrival node and stays there -->
    <section v-if="showPrepared" class="space-y-2 text-sm" data-testid="migration-prepared">
      <h2 class="text-lg font-semibold">{{ m.state === "returned" ? t("migration.back.left", names) : t("migration.prepared.title", names) }}</h2>
      <p>{{ m.state === "returned" ? t(m.origin_data === "returned" ? "migration.back.leftHelpReturned" : "migration.back.leftHelp", names) : t("migration.prepared.help", names) }}</p>
      <ObjectGroups :groups="prepared" />
      <p v-if="m.prepared?.portainer_stack">{{ t("migration.prepared.portainerStack") }}</p>
      <p v-if="removeFailed" class="text-danger-ink" data-testid="migration-remove-failed">{{ t("migration.prepared.removeFailed", { reason: removeFailed }) }}</p>
    </section>

    <!-- The steps of the current stretch and the operations on the nodes -->
    <details v-if="stretch.length || m.children.length" class="rounded-lg border border-border px-3 py-2 text-sm" :open="stepsOpen" data-testid="migration-progress">
      <summary class="cursor-pointer py-1 text-base font-semibold">{{ t(live ? "migration.progressTitle" : "migration.stepsTitle") }}</summary>
      <div class="mt-2 space-y-4 pb-2">
        <ol v-if="stretch.length" class="space-y-1.5" data-testid="migration-stretch-steps">
          <li v-for="s in stretch" :key="s.name" class="flex items-start gap-2" :data-testid="`stretch-step-${s.name}`">
            <span class="w-28 shrink-0 sm:w-32"><UiBadge :tone="stateLook(s.state).tone" :icon="stateLook(s.state).icon">{{ stepState(s.state) }}</UiBadge></span>
            <span class="min-w-0 pt-0.5">
              {{ stepName(s.name) }}
              <span v-if="s.started_at && s.finished_at" class="ml-1 whitespace-nowrap text-muted-foreground">{{ duration(Date.parse(s.finished_at) - Date.parse(s.started_at)) }}</span>
              <span v-if="s.message" class="block text-muted-foreground">{{ stepMessage(s.name, s.message) }}</span>
            </span>
          </li>
        </ol>
        <div v-if="m.children.length" class="space-y-2">
          <h3 class="font-semibold">{{ t("migration.children.title") }}</h3>
          <ul class="space-y-2" data-testid="migration-children">
            <li v-for="c in m.children" :key="c.id" class="flex items-start gap-2" :data-testid="`migration-child-${c.id}`">
              <span class="w-28 shrink-0 sm:w-32"><UiBadge :tone="stateLook(childState(c.state)).tone" :icon="stateLook(childState(c.state)).icon">{{ t(`activity.states.${childState(c.state)}`) }}</UiBadge></span>
              <span class="min-w-0 flex-1 space-y-1 pt-0.5">
                <span class="block break-words">
                  <RouterLink :to="{ name: 'operation', params: { id: c.id } }" class="text-primary hover:underline">{{ childName(c) }}</RouterLink>
                  <span v-if="nodeOf(c)" class="ml-1 text-muted-foreground">{{ t("migration.children.on", { node: nodeOf(c) }) }}</span>
                </span>
                <span v-if="c.failure_reason" class="block text-danger-ink">{{ childFailure(c.failure_reason) }}</span>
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
            </li>
          </ul>
        </div>
        <RouterLink v-if="m.operation_id" :to="{ name: 'operation', params: { id: m.operation_id } }" class="inline-block text-primary hover:underline" data-testid="migration-operation">
          {{ t("restore.links.operation") }}
        </RouterLink>
      </div>
    </details>

    <!-- The checks as a record, once the user no longer works on them -->
    <details v-if="showChecks && !checksOpen" class="rounded-lg border border-border px-3 py-2 text-sm" :open="m.failure_reason === 'checks_failed'" data-testid="migration-checks-section">
      <summary class="cursor-pointer py-1 text-base font-semibold">{{ t("migration.checksDone") }}</summary>
      <p v-if="m.checked_at" class="mt-1 text-xs text-muted-foreground">{{ t("migration.checkedAt", { at: when(m.checked_at) }) }}</p>
      <CheckList :accepted="[]" class="my-2" :rows="views" readonly :level-labels="levelLabels" testid="migration-checks" />
    </details>

    <p v-if="m.retry_of" class="text-xs">
      <RouterLink :to="{ name: 'migration', params: { id: m.retry_of } }" class="text-primary hover:underline">{{ t("migration.record.retryOf") }}</RouterLink>
    </p>

    <!-- Dialogs -->
    <MigrationActionDialog
      v-model:open="opens.precopy"
      :title="t('migration.precopy.confirmTitle')"
      :description="t(hasDatabaseNone ? 'migration.precopy.confirmStops' : 'migration.precopy.confirm', { from, to })"
      :confirm-label="t('migration.precopy.start')"
      :stack="stack"
      :action="doPrecopy"
      @done="focusStatus"
      testid="dialog-precopy"
    >
      <p v-if="hasDatabaseNone && m.max_downtime_minutes">{{ t("migration.precopy.confirmStopsLimit", { minutes: m.max_downtime_minutes }) }}</p>
    </MigrationActionDialog>
    <MigrationActionDialog
      v-model:open="opens.switch"
      :title="t('migration.switch.start', { to })"
      :description="t('migration.switch.confirmIntro', names)"
      :confirm-label="t('migration.switch.start', { to })"
      :stack="stack"
      :action="doSwitch"
      @done="focusStatus"
      typed-name
      step-up
      :step-up-summary="t('migration.switch.stepUp', { stack, from, to })"
      danger
      testid="dialog-switch"
    >
      <ul class="list-disc space-y-1 pl-5" data-testid="switch-facts">
        <li v-for="line in summary.filter((l) => isPromise(l.key) || isLongCopy(l.key))" :key="line.key">{{ t(line.key, line.params) }}</li>
      </ul>
    </MigrationActionDialog>
    <MigrationActionDialog
      v-model:open="opens.cancel"
      :title="m.state === 'switching' ? t('migration.cancelSwitch') : t('migration.cancelTitle')"
      :description="m.state === 'switching' ? t('migration.cancelSwitchIntro', { from, to }) : t(hasPrepared ? 'migration.cancelIntro' : 'migration.cancelIntroNothing', { from, to })"
      :confirm-label="m.state === 'switching' ? t('migration.cancelSwitch') : t('migration.cancel')"
      :dismiss-label="t('migration.keepGoing')"
      :stack="stack"
      :action="doCancel"
      @done="focusStatus"
      testid="dialog-cancel"
    />
    <MigrationActionDialog
      v-model:open="opens.confirm"
      :title="t('migration.confirm.action', { from })"
      :description="t('migration.confirm.intro', { from })"
      :confirm-label="t('migration.confirm.action', { from })"
      :stack="stack"
      :action="doConfirm"
      @done="focusStatus"
      typed-name
      step-up
      :step-up-summary="t('migration.confirm.stepUp', { stack, from })"
      danger
      testid="dialog-confirm"
    >
      <div v-if="m.left" class="space-y-2">
        <h3 class="font-semibold">{{ t("migration.confirm.removed") }}</h3>
        <ObjectGroups :groups="leftGroups" />
        <p>{{ t(m.route === "portainer_move" ? "migration.confirm.alsoRemovedMove" : "migration.confirm.alsoRemoved", names) }}</p>
        <h3 class="pt-1 font-semibold">{{ t("migration.confirm.keptTitle", names) }}</h3>
        <ObjectGroups v-if="leftBinds.length" :groups="leftBinds" />
      </div>
      <p>{{ t("migration.confirm.binds") }}</p>
    </MigrationActionDialog>
    <MigrationActionDialog
      v-model:open="opens.return"
      :title="t('migration.back.action', { from })"
      :description="t('migration.back.intro', { from, to })"
      :confirm-label="t('migration.back.action', { from })"
      :stack="stack"
      :action="doReturn"
      @done="focusStatus"
      typed-name
      step-up
      :step-up-summary="t('migration.back.stepUp', { stack, from, to })"
      danger
      testid="dialog-return"
    >
      <label class="flex min-h-11 items-center gap-2 sm:min-h-0">
        <input v-model="copyFirst" type="checkbox" :disabled="dataPartial" :aria-describedby="dataPartial ? 'return-partial' : undefined" data-testid="return-copy-first" />
        {{ t("migration.back.copyFirst", { from, to }) }}
      </label>
      <p v-if="dataPartial" id="return-partial" data-testid="return-partial">{{ t("migration.back.partial", { from }) }}</p>
      <p data-testid="return-copy-text">
        {{ t(copyFirst ? "migration.back.copyFirstOn" : "migration.back.copyFirstOff", { from, to, date: when(m.switched_at) }) }}
        <template v-if="copyFirst && m.max_downtime_minutes">{{ t("migration.back.copyFirstLimit", { to, minutes: m.max_downtime_minutes }) }}</template>
      </p>
    </MigrationActionDialog>
    <MigrationActionDialog
      v-model:open="opens.returnLost"
      :title="t('migration.lost.action', { from, to })"
      :description="t(dataPartial && m.return_copy ? 'migration.lost.introCopy' : 'migration.lost.intro', { from, to, date: when(dataPartial && m.return_copy ? m.return_copy.copy_time : m.switched_at) })"
      :confirm-label="t('migration.lost.action', { from, to })"
      :stack="stack"
      :action="doReturnLost"
      @done="focusStatus"
      typed-name
      step-up
      :step-up-summary="t('migration.lost.stepUp', { stack, from, to })"
      danger
      testid="dialog-return-lost"
    >
      <ul class="list-disc space-y-1 pl-5">
        <li>{{ t("migration.lost.data", { from, to }) }}</li>
        <li>{{ t("migration.lost.comesBack", { from, to }) }}</li>
      </ul>
    </MigrationActionDialog>
    <MigrationActionDialog
      v-model:open="opens.startNew"
      :title="t('migration.back.startNew', { to })"
      :description="t('migration.back.startNewIntro', { from, to })"
      :confirm-label="t('migration.back.startNew', { to })"
      :stack="stack"
      :action="doStartNew"
      @done="focusStatus"
      typed-name
      step-up
      :step-up-summary="t('migration.back.startNewStepUp', { stack, to })"
      testid="dialog-start-new"
    />
    <MigrationActionDialog
      v-model:open="opens.close"
      :title="t('migration.close.action')"
      :description="t('migration.close.intro', { from })"
      :confirm-label="t('migration.close.action')"
      :stack="stack"
      :action="doClose"
      @done="focusStatus"
      typed-name
      step-up
      :step-up-summary="t('migration.close.stepUp', { stack, from })"
      danger
      testid="dialog-close"
    />
    <MigrationActionDialog
      v-model:open="opens.startOrigin"
      :title="t('migration.rollback.startOrigin', { from })"
      :description="t('migration.rollback.startOriginIntro', names)"
      :confirm-label="t('migration.rollback.startOrigin', { from })"
      :stack="stack"
      :action="doStartOrigin"
      @done="focusStatus"
      typed-name
      step-up
      :step-up-summary="t('migration.rollback.startOriginStepUp', { stack, from })"
      danger
      testid="dialog-start-origin"
    />
    <MigrationActionDialog
      v-model:open="opens.startOriginLost"
      :title="t('migration.lost.action', { from, to })"
      :description="t('migration.lost.introRollback', { from, to })"
      :confirm-label="t('migration.lost.action', { from, to })"
      :stack="stack"
      :action="doStartOriginLost"
      @done="focusStatus"
      typed-name
      step-up
      :step-up-summary="t('migration.lost.stepUp', { stack, from, to })"
      danger
      testid="dialog-start-origin-lost"
    >
      <p>{{ t("migration.lost.comesBack", { from, to }) }}</p>
    </MigrationActionDialog>
    <MigrationActionDialog
      v-model:open="opens.removePrepared"
      :title="m.state === 'returned' ? t('migration.back.remove', { to }) : t('migration.prepared.remove', { to })"
      :description="t('migration.prepared.removeIntro', { from, to })"
      :confirm-label="m.state === 'returned' ? t('migration.back.remove', { to }) : t('migration.prepared.remove', { to })"
      :stack="stack"
      :action="doRemovePrepared"
      @done="focusStatus"
      typed-name
      :step-up="removeNeedsStepUp"
      :step-up-summary="t('migration.back.removeStepUp', { stack, to })"
      danger
      testid="dialog-remove-prepared"
    />
    <MigrationActionDialog
      v-model:open="opens.closeChild"
      :title="t('migration.children.closeUnknown')"
      :description="childToClose ? t('migration.children.closeIntro', { name: childName(childToClose), node: nodeOf(childToClose) }) : ''"
      :confirm-label="t('migration.children.closeUnknown')"
      :stack="stack"
      :action="doCloseChild"
      @done="focusStatus"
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
