<script setup lang="ts">
// The progress page of a restore (`/restores/:id`): the parent's steps, the operations on
// the nodes (each linked to its Activity page), and the actions that match what happened.
import { computed, ref, watch } from "vue";
import { useI18n } from "vue-i18n";
import { useRoute, useRouter } from "vue-router";
import StepUpDialog from "@/components/StepUpDialog.vue";
import GitUpdates from "@/components/migration/GitUpdates.vue";
import TypedNameDialog from "@/components/nodes/TypedNameDialog.vue";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiBadge from "@/components/ui/UiBadge.vue";
import UiButton from "@/components/ui/UiButton.vue";
import UiInput from "@/components/ui/UiInput.vue";
import { ApiError } from "@/api/client";
import { errorKey } from "@/lib/errors";
import { formatDuration } from "@/lib/format";
import { usePolling } from "@/lib/polling";
import { canCancel, canSwitchRoute, failureActions, isLive, portainerErrorKey, restoresApi, updatesOpen, type RestoreChild, type RestoreDetail, type StackClaim } from "@/lib/restores";
import { useAuthStore } from "@/stores/auth";

const { t, locale } = useI18n();
const route = useRoute();
const router = useRouter();
const auth = useAuthStore();
const restore = ref<RestoreDetail | null>(null);
const claims = ref<StackClaim[]>([]);
/** Why an action failed. */
const error = ref("");
/** Why the last automatic load failed; gone with the next one that works. */
const loadError = ref("");
const typed = ref("");
const anywayOpen = ref(false);
/** Why the central refused "start anyway" (the arrival node still runs it, or cannot tell). */
const anywayRefused = ref("");
const id = computed(() => String(route.params.id));

/** Loads go on until a finished restore and what it left behind were both read; after that only
 * the Git updates may still change: every 10 s until they are settled. */
let settled = false;
let lastFetch = 0;
const { refresh } = usePolling(async ({ background }) => {
  if (settled && background && !(updatesOpen(restore.value) && Date.now() - lastFetch >= 10_000)) return;
  settled = false;
  try {
    const r = await restoresApi.get(id.value, { background });
    restore.value = r;
    lastFetch = Date.now();
    if (!isLive(r)) {
      if (r.mode === "full_stack") {
        claims.value = (await restoresApi.claims(r.stack_id, { background })).claims.filter((c) => c.restore_id === r.id);
      }
      settled = true;
    }
    loadError.value = "";
  } catch (err) {
    loadError.value = t(errorKey(err, "restore"));
  }
}, 2000);
// Another restore opened from this page: start again from its own data.
watch(id, () => {
  restore.value = null;
  claims.value = [];
  void refresh();
});

const state = computed(() => restore.value?.run_state ?? restore.value?.state ?? "");
/** Why the Portainer route failed (a fixed code from the central), as a sentence. */
const portainerError = computed(() => {
  const code = restore.value?.result?.portainer_error;
  if (typeof code !== "string" || !code) return "";
  return t(portainerErrorKey(code), { code });
});
/** Why the Git updates of the old stack are still paused once the run has ended. */
const updatesPaused = computed(() => {
  const r = restore.value;
  if (!r || isLive(r)) return "";
  if (r.switched_at) return t("migration.updates.oldStack");
  return r.failure_reason === "rollback_blocked" ? t("migration.updates.blocked") : "";
});
/** "Try now" for the Git updates: refused when they were put back in the meantime. */
async function retryUpdates() {
  await restoresApi.portainerRetry(id.value).catch((err: unknown) => {
    if (!(err instanceof ApiError && err.code === "not_waiting")) throw err;
  });
}
const actions = computed(() => (restore.value && auth.isAdmin ? failureActions(restore.value) : []));
const tone = (s: string) =>
  s === "done" || s === "succeeded" ? "success" : s === "failed" ? "danger" : s === "running" ? "info" : s === "unknown" ? "warning" : "neutral";

async function act(fn: () => Promise<unknown>) {
  error.value = "";
  try {
    await fn();
    await refresh();
  } catch (err) {
    error.value = t(errorKey(err, "restore"));
  }
}

async function again(kind: "undo" | "retry") {
  if (!restore.value) return;
  try {
    const { restore_id } = kind === "undo" ? await restoresApi.undo(restore.value.id) : await restoresApi.retry(restore.value.id);
    await router.push(`/stacks/${restore.value.stack_id}/restore?plan=${restore_id}`);
  } catch (err) {
    error.value = t(errorKey(err, "restore"));
  }
}

async function startAnyway(code: string) {
  if (!restore.value) return;
  anywayRefused.value = "";
  try {
    await restoresApi.startAnyway(restore.value.id, typed.value, code);
  } catch (err) {
    if (err instanceof ApiError && ["arrival_running", "arrival_unreachable", "portainer_deploying"].includes(err.code ?? "")) {
      anywayRefused.value = t(`restore.startAnywayRefused.${err.code}`);
      return;
    }
    throw err;
  }
}

/** Closing a node operation whose outcome is unknown: typed name, then a code. The safety copy
 * is a backup and is closed from its own Activity page. */
const childToClose = ref("");
const closeTypedOpen = ref(false);
const closeCodeOpen = ref(false);
let closeName = "";
const canCloseChild = (c: RestoreChild) => auth.isAdmin && c.state === "unknown" && c.type !== "backup";
function askClose(c: RestoreChild) {
  childToClose.value = c.id;
  closeTypedOpen.value = true;
}
function onCloseTyped(name: string) {
  closeName = name;
  closeTypedOpen.value = false;
  closeCodeOpen.value = true;
}
async function closeChild(code: string) {
  await restoresApi.closeChild(id.value, childToClose.value, closeName, code);
}

async function forget(claim: StackClaim) {
  if (!restore.value) return;
  await act(() => restoresApi.forgetClaim(restore.value!.stack_id, claim.id, typed.value));
}
</script>

<template>
  <section v-if="restore" class="mx-auto max-w-4xl space-y-6">
    <header class="flex flex-wrap items-center justify-between gap-2">
      <h1 class="text-2xl font-semibold">{{ t("restore.progress.title", { stack: restore.stack_name ?? "" }) }}</h1>
      <UiBadge :tone="tone(state)" data-testid="restore-state">{{ t(`restore.states.${state}`) }}</UiBadge>
    </header>
    <p class="text-sm">{{ t(`restore.modes.${restore.mode}`) }} — {{ restore.target_node_name }}</p>
    <UiAlert v-if="error" variant="error">{{ error }}</UiAlert>
    <UiAlert v-if="loadError" variant="error" data-testid="load-error">{{ loadError }}</UiAlert>
    <UiAlert v-if="restore.failure_reason" variant="error" data-testid="failure">
      {{ t(`restore.failures.${restore.failure_reason}`) }}
      <span v-if="restore.data_written && restore.mode !== 'new_volumes' && restore.failure_reason === 'data_failed'"> {{ t("restore.progress.partial") }}</span>
      <span v-if="portainerError" data-testid="portainer-error"> {{ portainerError }}</span>
    </UiAlert>
    <UiAlert v-if="restore.phase === 'waiting_portainer'" variant="warning" data-testid="waiting-portainer">
      {{ t("restore.progress.waitingPortainer") }}
      <div v-if="auth.isAdmin" class="mt-2 flex gap-2">
        <UiButton size="sm" @click="act(() => restoresApi.portainerRetry(restore!.id))">{{ t("restore.progress.tryNow") }}</UiButton>
        <UiButton v-if="canSwitchRoute(restore)" size="sm" variant="secondary" data-testid="switch-route" @click="act(() => restoresApi.route(restore!.id))">{{ t("restore.wizard.switchRoute") }}</UiButton>
      </div>
    </UiAlert>
    <GitUpdates :updates="restore.updates" :admin="auth.isAdmin && restore.phase !== 'waiting_portainer'" :paused="updatesPaused" @retry="act(retryUpdates)" />
    <p v-if="restore.downtime_ms !== null" class="text-sm">{{ t("restore.progress.downtime", { duration: formatDuration(restore.downtime_ms, locale) }) }}</p>

    <section class="space-y-2">
      <h2 class="text-lg font-semibold">{{ t("restore.progress.steps") }}</h2>
      <ol class="space-y-1 text-sm" data-testid="restore-steps">
        <li v-for="s in restore.steps" :key="s.name" class="flex items-center gap-2">
          <UiBadge :tone="tone(s.state)">{{ t(`restore.stepStates.${s.state}`) }}</UiBadge>
          {{ t(`restore.steps.${s.name}`) }}
        </li>
      </ol>
    </section>

    <RouterLink
      v-if="restore.operation_id"
      :to="{ name: 'operation', params: { id: restore.operation_id } }"
      class="inline-block text-sm text-primary hover:underline"
      data-testid="restore-operation"
      >{{ t("restore.links.operation") }}</RouterLink
    >
    <section class="space-y-2">
      <h2 class="text-lg font-semibold">{{ t("restore.progress.children") }}</h2>
      <ul class="space-y-1 text-sm" data-testid="restore-children">
        <li v-for="c in restore.children" :key="c.id" class="flex items-center gap-2">
          <UiBadge :tone="tone(c.state)">{{ t(`restore.states.${c.state}`) }}</UiBadge>
          <RouterLink :to="`/activity/${c.id}`" class="text-primary hover:underline">{{ t(`restore.childTypes.${c.type.replaceAll('.', '_')}`) }}</RouterLink>
          <span v-if="c.progress?.percent !== undefined && c.progress.percent >= 0">{{ c.progress.percent }}%</span>
          <UiButton v-if="canCloseChild(c)" size="sm" variant="danger" data-testid="close-child" @click="askClose(c)">{{ t("restore.progress.closeChild") }}</UiButton>
        </li>
      </ul>
    </section>

    <section v-if="restore.mode === 'new_volumes' && state === 'succeeded'">
      <UiAlert variant="info">{{ t("restore.progress.newVolumesHelp") }}</UiAlert>
    </section>
    <section v-if="restore.mode === 'full_stack' && restore.switched_at" class="space-y-2">
      <UiAlert variant="info" data-testid="proxy-reminder">{{ t("restore.progress.proxyReminder", { origin: claims[0]?.node_name ?? "", node: restore.target_node_name ?? "" }) }}</UiAlert>
      <div v-if="claims.length" class="space-y-2" data-testid="remnants">
        <h2 class="text-lg font-semibold">{{ t("restore.progress.remnants") }}</h2>
        <p class="text-sm">{{ t("restore.progress.remnantHelp") }}</p>
        <UiInput v-if="auth.isAdmin" v-model="typed" :label="t('restore.wizard.typeName')" autocomplete="off" />
        <ul class="text-sm">
          <li v-for="cl in claims" :key="cl.id">
            {{ cl.node_name }}: {{ (cl.detail?.containers ?? []).map((x) => x.name).join(", ") || cl.key }}
            <UiButton v-if="auth.isAdmin" size="sm" variant="ghost" data-testid="forget-remnant" :disabled="typed !== restore.stack_name" @click="forget(cl)">{{ t("restore.progress.forget") }}</UiButton>
          </li>
        </ul>
      </div>
    </section>

    <section v-if="actions.length || (auth.isAdmin && canCancel(restore))" class="space-y-2" data-testid="restore-actions">
      <UiInput v-if="actions.includes('startAnyway')" v-model="typed" :label="t('restore.wizard.typeName')" autocomplete="off" />
      <UiAlert v-if="anywayRefused" variant="warning" data-testid="start-anyway-refused">{{ anywayRefused }}</UiAlert>
      <div class="flex flex-wrap gap-2">
        <UiButton v-if="actions.includes('undo')" data-testid="action-undo" @click="again('undo')">{{ t("restore.actions.undo") }}</UiButton>
        <UiButton v-if="actions.includes('retry')" variant="secondary" data-testid="action-retry" @click="again('retry')">{{ t("restore.actions.retry") }}</UiButton>
        <UiButton
          v-if="actions.includes('startAnyway')"
          variant="danger"
          :disabled="typed !== restore.stack_name"
          data-testid="action-start-anyway"
          @click="anywayOpen = true"
        >
          {{ t("restore.actions.startAnyway") }}
        </UiButton>
        <UiButton v-if="canCancel(restore)" variant="secondary" data-testid="action-cancel" @click="act(() => restoresApi.cancel(restore!.id))">
          {{ t("restore.progress.cancel") }}
        </UiButton>
      </div>
    </section>
    <StepUpDialog
      v-model:open="anywayOpen"
      :summary="t('restore.actions.startAnywaySummary', { stack: restore.stack_name ?? '' })"
      :action="startAnyway"
      error-context="restore"
      danger
      @done="act(async () => undefined)"
    />
    <TypedNameDialog
      v-if="restore.stack_name"
      v-model:open="closeTypedOpen"
      :name="restore.stack_name"
      :title="t('activity.close.title')"
      :description="t('restore.progress.closeChildText')"
      :typed-label="t('activity.close.label', { name: restore.stack_name })"
      :mismatch-text="t('activity.close.mismatch', { name: restore.stack_name })"
      :confirm-label="t('restore.progress.closeChild')"
      @confirm="onCloseTyped"
    />
    <StepUpDialog
      v-model:open="closeCodeOpen"
      :summary="t('activity.close.summary')"
      :action="closeChild"
      :confirm-label="t('restore.progress.closeChild')"
      error-context="restore"
      danger
      @done="act(async () => undefined)"
    />
  </section>
  <UiAlert v-else-if="loadError" variant="error">{{ loadError }}</UiAlert>
</template>
