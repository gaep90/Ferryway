<script setup lang="ts">
import { CircleCheck, ShieldAlert, TriangleAlert, Wrench } from "@lucide/vue";
import { computed, ref } from "vue";
import { useI18n } from "vue-i18n";
import { ApiError, StepUpError } from "@/api/client";
import type { RepositoryMaintenance, UnknownSnapshot } from "@/api/maintenance";
import { maintenanceApi } from "@/api/maintenance";
import StepUpDialog from "@/components/StepUpDialog.vue";
import TypedNameDialog from "@/components/nodes/TypedNameDialog.vue";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiBadge from "@/components/ui/UiBadge.vue";
import UiButton from "@/components/ui/UiButton.vue";
import { useLocale } from "@/i18n";
import { formatDateTime } from "@/lib/format";
import { MAINTENANCE_POLL_MS, maintenanceErrorKey, reasonCodeKey } from "@/lib/maintenance";
import { type PollRun, usePolling } from "@/lib/polling";

/** Destinations page, maintenance of the repositories: "to verify", last check (subset, full
 * read), last prune and cleanup, unknown copies with acknowledge and delete; admins start a
 * check, a full read or a prune. */
defineProps<{ admin: boolean }>();
const { t } = useI18n();
const { locale } = useLocale();

const rows = ref<RepositoryMaintenance[] | null>(null);
const unknown = ref<UnknownSnapshot[]>([]);
const loadError = ref("");

async function load(run: PollRun = { background: false }) {
  try {
    const [r, u] = await Promise.all([maintenanceApi.repositories({ background: run.background }), maintenanceApi.unknown({ background: run.background })]);
    rows.value = r;
    unknown.value = u.filter((x) => x.state === "open" || x.state === "acknowledged");
    loadError.value = "";
  } catch (err) {
    loadError.value = t(maintenanceErrorKey(err));
  }
}
const { refresh } = usePolling(load, MAINTENANCE_POLL_MS);

function title(r: RepositoryMaintenance): string {
  return r.kind === "catalog"
    ? t("maintenance.repositories.catalog", { destination: r.destination_name ?? "" })
    : t("maintenance.repositories.stackOn", { stack: r.stack_name ?? "", destination: r.destination_name ?? "" });
}
function outcome(value: string | null): string {
  return value ? t(`maintenance.outcomes.${value}`) : t("maintenance.repositories.never");
}
function reason(code: string | null | undefined): string {
  const key = reasonCodeKey(code);
  return key ? t(key) : "";
}
function checkLine(r: RepositoryMaintenance): string {
  if (!r.last_check_at && !r.last_check_outcome) return t("maintenance.repositories.never");
  const parts = [r.last_check_at ? formatDateTime(r.last_check_at, locale.value) : "", outcome(r.last_check_outcome)];
  const d = r.last_check_detail;
  if (d?.subset) parts.push(t("maintenance.repositories.subset", { n: d.subset, of: d.of ?? r.check_subsets }));
  const why = reason(d?.reason);
  if (why) parts.push(why);
  return parts.filter(Boolean).join(" · ");
}
function fullLine(r: RepositoryMaintenance): string {
  if (r.subsets_done > 0) return t("maintenance.repositories.fullProgress", { k: r.subsets_done, of: r.check_subsets });
  if (r.last_full_read_at) return t("maintenance.repositories.fullRead", { date: formatDateTime(r.last_full_read_at, locale.value) });
  return "";
}
function pruneLine(r: RepositoryMaintenance): string {
  if (!r.last_prune_at) return t("maintenance.repositories.never");
  const why = reason(r.last_prune_detail?.reason);
  return [formatDateTime(r.last_prune_at, locale.value), outcome(r.last_prune_outcome), why].filter(Boolean).join(" · ");
}
const anyToVerify = computed(() => rows.value?.some((r) => r.to_verify) ?? false);

const message = ref("");
const error = ref("");
const busy = ref(false);
async function run(action: () => Promise<unknown>, done = "maintenance.repositories.started") {
  if (busy.value) return;
  busy.value = true;
  message.value = "";
  error.value = "";
  try {
    await action();
    message.value = done ? t(done) : "";
    await refresh();
  } catch (err) {
    error.value = t(maintenanceErrorKey(err));
  } finally {
    busy.value = false;
  }
}

// Prune of a repository to verify: typed stack name first.
const forceTarget = ref<RepositoryMaintenance | null>(null);
const forceOpen = ref(false);
function askPrune(r: RepositoryMaintenance) {
  if (!r.repository_id) return;
  if (r.to_verify) {
    forceTarget.value = r;
    forceOpen.value = true;
    return;
  }
  void run(() => maintenanceApi.prune(r.repository_id!));
}
function onForce(name: string) {
  const r = forceTarget.value;
  if (r?.repository_id) void run(() => maintenanceApi.prune(r.repository_id!, true, name));
}

// Unknown copies.
const deleteTarget = ref<UnknownSnapshot | null>(null);
const typedOpen = ref(false);
const stepOpen = ref(false);
let typedName = "";
let refused = false;
function askDelete(u: UnknownSnapshot) {
  deleteTarget.value = u;
  error.value = "";
  message.value = "";
  typedOpen.value = true;
}
function onTyped(name: string) {
  typedName = name;
  stepOpen.value = true;
}
async function deleteUnknown(code: string) {
  if (!deleteTarget.value) return;
  refused = false;
  try {
    await maintenanceApi.deleteUnknown(deleteTarget.value.id, typedName, code);
  } catch (err) {
    if (err instanceof StepUpError || !(err instanceof ApiError)) throw err;
    refused = true;
    error.value = t(maintenanceErrorKey(err));
  }
}
async function onDeleted() {
  if (!refused) message.value = t("maintenance.repositories.started");
  await refresh();
}
const deleteSummary = computed(() =>
  deleteTarget.value
    ? t("maintenance.unknown.deleteSummary", { id: deleteTarget.value.snapshot_id.slice(0, 12), name: deleteTarget.value.stack_name ?? "" })
    : "",
);
</script>

<template>
  <section class="space-y-4" aria-labelledby="repo-maintenance-title" data-testid="repository-maintenance">
    <div>
      <h2 id="repo-maintenance-title" class="flex items-center gap-2 text-lg font-semibold">
        <Wrench class="size-5 text-muted-foreground" aria-hidden="true" />
        {{ t("maintenance.repositories.title") }}
      </h2>
      <p class="mt-1 max-w-3xl text-sm text-muted-foreground">{{ t("maintenance.repositories.intro") }}</p>
    </div>
    <UiAlert v-if="loadError" variant="error">{{ loadError }}</UiAlert>
    <UiAlert v-if="message" variant="info" data-testid="repo-maintenance-message">{{ message }}</UiAlert>
    <UiAlert v-if="error" variant="error" data-testid="repo-maintenance-error">{{ error }}</UiAlert>
    <UiAlert v-if="anyToVerify" variant="warning" :title="t('maintenance.repositories.toVerifyTitle')" data-testid="repo-to-verify-help">
      {{ t("maintenance.repositories.toVerifyText") }}
    </UiAlert>

    <p v-if="rows && rows.length === 0" class="text-sm text-muted-foreground">{{ t("maintenance.repositories.empty") }}</p>
    <div v-else-if="rows" class="overflow-x-auto rounded-xl border border-border bg-card">
      <table class="w-full min-w-[56rem] text-left text-sm" data-testid="repo-maintenance-table">
        <thead class="border-b border-border text-xs text-muted-foreground uppercase">
          <tr>
            <th scope="col" class="px-4 py-2.5 font-medium">{{ t("maintenance.repositories.columns.repository") }}</th>
            <th scope="col" class="px-4 py-2.5 font-medium">{{ t("maintenance.repositories.columns.status") }}</th>
            <th scope="col" class="px-4 py-2.5 font-medium">{{ t("maintenance.repositories.columns.check") }}</th>
            <th scope="col" class="px-4 py-2.5 font-medium">{{ t("maintenance.repositories.columns.prune") }}</th>
            <th scope="col" class="px-4 py-2.5 font-medium">{{ t("maintenance.repositories.columns.unknown") }}</th>
            <th v-if="admin" scope="col" class="px-4 py-2.5 font-medium">{{ t("maintenance.repositories.columns.actions") }}</th>
          </tr>
        </thead>
        <tbody class="divide-y divide-border">
          <tr v-for="r in rows" :key="r.target" :data-testid="`repo-maintenance-${r.stack_name ?? r.target}`">
            <td class="px-4 py-2.5">{{ title(r) }}</td>
            <td class="px-4 py-2.5">
              <UiBadge v-if="r.to_verify" tone="danger" :icon="ShieldAlert" data-testid="repo-to-verify">{{ t("maintenance.repositories.toVerify") }}</UiBadge>
              <UiBadge v-else-if="r.status && r.status !== 'ready'" :tone="r.status === 'missing' ? 'warning' : 'danger'" :icon="TriangleAlert">
                {{ t(`destinations.repositories.statuses.${r.status}`) }}
              </UiBadge>
              <UiBadge v-else tone="success" :icon="CircleCheck">{{ t("maintenance.repositories.ready") }}</UiBadge>
            </td>
            <td class="px-4 py-2.5">
              <p data-testid="repo-check-line">{{ checkLine(r) }}</p>
              <p v-if="fullLine(r)" class="text-xs text-muted-foreground">{{ fullLine(r) }}</p>
            </td>
            <td class="px-4 py-2.5">
              <p v-if="r.kind === 'repository'">{{ pruneLine(r) }}</p>
              <p v-if="r.last_forget_at" class="text-xs text-muted-foreground">
                {{ t("maintenance.repositories.columns.cleanup") }}: {{ formatDateTime(r.last_forget_at, locale) }}
              </p>
            </td>
            <td class="px-4 py-2.5">
              <UiBadge v-if="r.unknown_open" tone="warning" :icon="TriangleAlert">{{ r.unknown_open }}</UiBadge>
              <span v-else>0</span>
            </td>
            <td v-if="admin" class="space-x-1 px-4 py-2.5 whitespace-nowrap">
              <template v-if="r.repository_id">
                <UiButton size="sm" variant="ghost" :disabled="busy" :data-testid="`repo-check-${r.stack_name}`" @click="run(() => maintenanceApi.check(r.repository_id!, false))">
                  {{ t("maintenance.repositories.checkNow") }}
                </UiButton>
                <UiButton size="sm" variant="ghost" :disabled="busy" :data-testid="`repo-check-all-${r.stack_name}`" @click="run(() => maintenanceApi.check(r.repository_id!, true))">
                  {{ t("maintenance.repositories.checkAll") }}
                </UiButton>
                <UiButton size="sm" variant="ghost" :disabled="busy" :data-testid="`repo-prune-${r.stack_name}`" @click="askPrune(r)">
                  {{ t("maintenance.repositories.pruneNow") }}
                </UiButton>
              </template>
            </td>
          </tr>
        </tbody>
      </table>
    </div>

    <div class="space-y-2">
      <h3 class="font-semibold">{{ t("maintenance.unknown.title") }}</h3>
      <p class="max-w-3xl text-sm text-muted-foreground">{{ t("maintenance.unknown.intro") }}</p>
      <p v-if="unknown.length === 0" class="text-sm text-muted-foreground">{{ t("maintenance.unknown.empty") }}</p>
      <div v-else class="overflow-x-auto">
        <table class="w-full min-w-[44rem] text-left text-sm" data-testid="unknown-table">
          <thead class="text-xs text-muted-foreground uppercase">
            <tr>
              <th scope="col" class="py-1 pr-3 font-medium">{{ t("maintenance.unknown.columns.repository") }}</th>
              <th scope="col" class="py-1 pr-3 font-medium">{{ t("maintenance.unknown.columns.time") }}</th>
              <th scope="col" class="py-1 pr-3 font-medium">{{ t("maintenance.unknown.columns.host") }}</th>
              <th scope="col" class="py-1 pr-3 font-medium">{{ t("maintenance.unknown.columns.tags") }}</th>
              <th scope="col" class="py-1 pr-3 font-medium">{{ t("maintenance.unknown.columns.state") }}</th>
              <th v-if="admin" scope="col" class="py-1 font-medium">{{ t("maintenance.unknown.columns.actions") }}</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-border">
            <tr v-for="u in unknown" :key="u.id" :data-testid="`unknown-${u.snapshot_id.slice(0, 12)}`">
              <td class="py-1 pr-3">{{ u.stack_name }}</td>
              <td class="py-1 pr-3 whitespace-nowrap">{{ u.snapshot_time ? formatDateTime(u.snapshot_time, locale) : "–" }}</td>
              <!-- Values written by whoever made the snapshot: plain text only. -->
              <td class="py-1 pr-3 break-all">{{ u.hostname }}</td>
              <td class="py-1 pr-3 break-all">{{ u.tags.join(", ") }}</td>
              <td class="py-1 pr-3">{{ t(`maintenance.unknown.states.${u.state}`) }}</td>
              <td v-if="admin" class="space-x-1 py-1 whitespace-nowrap">
                <UiButton v-if="u.state === 'open'" size="sm" variant="ghost" :data-testid="`unknown-ack-${u.id}`" :disabled="busy" @click="run(() => maintenanceApi.acknowledge(u.id), '')">
                  {{ t("maintenance.unknown.acknowledge") }}
                </UiButton>
                <UiButton size="sm" variant="ghost" :data-testid="`unknown-delete-${u.id}`" @click="askDelete(u)">
                  {{ t("maintenance.unknown.delete") }}
                </UiButton>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <TypedNameDialog
      v-model:open="forceOpen"
      :name="forceTarget?.stack_name ?? ''"
      :title="t('maintenance.repositories.forceTitle')"
      :description="t('maintenance.repositories.forceIntro')"
      :typed-label="t('maintenance.repositories.forceLabel', { name: forceTarget?.stack_name ?? '' })"
      :mismatch-text="t('maintenance.repositories.forceMismatch', { name: forceTarget?.stack_name ?? '' })"
      :confirm-label="t('maintenance.repositories.forceConfirm')"
      @confirm="onForce"
    />
    <TypedNameDialog
      v-model:open="typedOpen"
      :name="deleteTarget?.stack_name ?? ''"
      :title="t('maintenance.unknown.deleteTitle')"
      :description="t('maintenance.unknown.deleteIntro')"
      :typed-label="t('maintenance.copies.deleteLabel', { name: deleteTarget?.stack_name ?? '' })"
      :mismatch-text="t('maintenance.copies.deleteMismatch', { name: deleteTarget?.stack_name ?? '' })"
      :confirm-label="t('maintenance.copies.deleteConfirm')"
      @confirm="onTyped"
    />
    <StepUpDialog
      v-model:open="stepOpen"
      :summary="deleteSummary"
      :action="deleteUnknown"
      :confirm-label="t('maintenance.unknown.delete')"
      danger
      @done="onDeleted"
    />
  </section>
</template>
