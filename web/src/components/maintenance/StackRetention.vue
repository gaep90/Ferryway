<script setup lang="ts">
import { Archive, Pin, PinOff, Play, ShieldCheck, Trash2, TriangleAlert } from "@lucide/vue";
import { computed, reactive, ref, watch } from "vue";
import { useI18n } from "vue-i18n";
import { ApiError, StepUpError } from "@/api/client";
import type { RetentionCopy, RetentionCounts, RetentionPreview, StackRetention } from "@/api/maintenance";
import { maintenanceApi } from "@/api/maintenance";
import StepUpDialog from "@/components/StepUpDialog.vue";
import TypedNameDialog from "@/components/nodes/TypedNameDialog.vue";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiBadge from "@/components/ui/UiBadge.vue";
import UiButton from "@/components/ui/UiButton.vue";
import UiDialog from "@/components/ui/UiDialog.vue";
import UiInput from "@/components/ui/UiInput.vue";
import { useLocale } from "@/i18n";
import { formatDateTime } from "@/lib/format";
import {
  COUNT_FIELDS,
  type CountField,
  countsForm,
  MAINTENANCE_POLL_MS,
  maintenanceErrorKey,
  parseCounts,
  reasonMessage,
} from "@/lib/maintenance";
import { type PollRun, usePolling } from "@/lib/polling";

/** Retention tab of a stack: rules with a live preview, "apply now", and the copies with why
 * each is kept (pin, unpin, delete by hand). */
const props = defineProps<{ stackId: string; stackName: string; admin: boolean }>();
const { t } = useI18n();
const { locale } = useLocale();

const retention = ref<StackRetention | null>(null);
const copies = ref<RetentionCopy[] | null>(null);
const showRemoved = ref(false);
const loadError = ref("");

const form = reactive<Record<CountField, string>>({ keep_last: "0", daily: "7", weekly: "4", monthly: "6", yearly: "0" });
const useDefault = ref(true);
/** The form differs from the saved rules: a refresh leaves it alone. */
const dirty = computed(() => {
  const r = retention.value;
  if (!r) return false;
  if (useDefault.value !== (r.source === "default")) return true;
  if (useDefault.value) return false;
  const counts = parseCounts(form);
  return counts === null || COUNT_FIELDS.some((f) => counts[f] !== r.policy[f]);
});

async function load(run: PollRun = { background: false }) {
  try {
    const [r, c] = await Promise.all([
      maintenanceApi.retention(props.stackId, { background: run.background }),
      maintenanceApi.copies(props.stackId, showRemoved.value, { background: run.background }),
    ]);
    const editing = dirty.value; // compared with the rules shown so far, not with the new answer
    retention.value = r;
    copies.value = c;
    loadError.value = "";
    if (!editing) {
      Object.assign(form, countsForm(r.policy));
      useDefault.value = r.source === "default";
    }
  } catch (err) {
    loadError.value = t(maintenanceErrorKey(err));
  }
}
const { refresh } = usePolling(load, MAINTENANCE_POLL_MS);
watch(showRemoved, () => void refresh());

const wanted = computed<RetentionCounts | null>(() => (useDefault.value ? retention.value?.default ?? null : parseCounts(form)));
const invalid = computed(() => !useDefault.value && parseCounts(form) === null);
const defaultSummary = computed(() => (retention.value ? t("maintenance.retention.summary", { ...retention.value.default }) : ""));

// --- preview ---------------------------------------------------------------------------
const preview = ref<RetentionPreview | null>(null);
let previewTimer: ReturnType<typeof setTimeout> | null = null;
let previewRun = 0; // only the newest request may answer
function schedulePreview() {
  if (!props.admin) return;
  if (previewTimer) clearTimeout(previewTimer);
  previewTimer = setTimeout(async () => {
    const counts = wanted.value;
    const run = ++previewRun;
    if (!counts) {
      preview.value = null;
      return;
    }
    let answer: RetentionPreview | null = null;
    try {
      answer = await maintenanceApi.preview(props.stackId, useDefault.value ? null : counts);
    } catch {
      /* no preview: the central still asks for the name when copies would go */
    }
    if (run === previewRun) preview.value = answer;
  }, 300);
}
watch([() => ({ ...form }), useDefault], () => schedulePreview());
watch(retention, (r, old) => {
  if (r && !old) schedulePreview();
});

const copyDate = (id: string) => {
  const c = copies.value?.find((x) => x.id === id);
  return c ? formatDateTime(c.snapshot_time ?? c.created_at, locale.value) : id.slice(0, 8);
};

// --- save and apply -------------------------------------------------------------------------
const saving = ref(false);
const saveMessage = ref("");
const saveError = ref("");
const typedOpen = ref(false);

async function save(name?: string) {
  saveError.value = "";
  saveMessage.value = "";
  const counts = wanted.value;
  if (!counts) {
    saveError.value = t("maintenance.retention.invalid");
    return;
  }
  if (!name && (preview.value?.newly_forgotten.length ?? 0) > 0) {
    typedOpen.value = true;
    return;
  }
  saving.value = true;
  try {
    retention.value = await maintenanceApi.savePolicy(props.stackId, useDefault.value ? null : counts, name);
    saveMessage.value = t("maintenance.retention.saved");
    await load();
  } catch (err) {
    if (!name && err instanceof ApiError && err.code === "typed_name_required") typedOpen.value = true;
    else saveError.value = t(maintenanceErrorKey(err));
  } finally {
    saving.value = false;
  }
}

const applying = ref(false);
const applied = ref<string | null>(null);
async function applyNow() {
  applying.value = true;
  saveError.value = "";
  try {
    applied.value = (await maintenanceApi.apply(props.stackId)).operation_id;
  } catch (err) {
    saveError.value = t(maintenanceErrorKey(err));
  } finally {
    applying.value = false;
  }
}

// --- copies -----------------------------------------------------------------------------
const KINDS = ["scheduled", "manual", "pre_restore", "migration", "image"];
function kindLabel(kind: string): string {
  return KINDS.includes(kind) ? t(`backup.copies.kinds.${kind}`) : kind;
}
function reasons(c: RetentionCopy): string[] {
  return (c.retention_reasons ?? []).map((r) => {
    const m = reasonMessage(r);
    const until = r.until ? formatDateTime(r.until, locale.value) : "";
    return t(m.key, { ...m.params, until });
  });
}

const actionError = ref("");
const actionMessage = ref("");
const pinTarget = ref<RetentionCopy | null>(null);
const pinOpen = ref(false);
const pinNote = ref("");
const pinError = ref("");
const pinning = ref(false);
function askPin(c: RetentionCopy) {
  pinTarget.value = c;
  pinNote.value = "";
  pinError.value = "";
  pinOpen.value = true;
}
async function pin() {
  if (!pinTarget.value || pinning.value) return;
  actionError.value = "";
  pinError.value = "";
  pinning.value = true;
  try {
    await maintenanceApi.pin(pinTarget.value.id, pinNote.value.trim());
    pinOpen.value = false;
    await load();
  } catch (err) {
    pinError.value = t(maintenanceErrorKey(err));
  } finally {
    pinning.value = false;
  }
}
async function unpin(c: RetentionCopy) {
  actionError.value = "";
  try {
    await maintenanceApi.unpin(c.id);
    await load();
  } catch (err) {
    actionError.value = t(maintenanceErrorKey(err));
  }
}

const deleteTarget = ref<RetentionCopy | null>(null);
const deleteTypedOpen = ref(false);
const deleteStepOpen = ref(false);
let typedName = "";
function askDelete(c: RetentionCopy) {
  deleteTarget.value = c;
  actionError.value = "";
  actionMessage.value = "";
  deleteTypedOpen.value = true;
}
function onDeleteTyped(name: string) {
  typedName = name;
  deleteStepOpen.value = true;
}
let deleteRefused = false;
async function deleteCopy(code: string) {
  if (!deleteTarget.value) return;
  deleteRefused = false;
  try {
    await maintenanceApi.deleteCopy(deleteTarget.value.id, typedName, code);
  } catch (err) {
    // A refused code stays in the dialog; a refusal of the delete itself is shown here.
    if (err instanceof StepUpError || !(err instanceof ApiError)) throw err;
    deleteRefused = true;
    actionError.value = t(maintenanceErrorKey(err));
  }
}
async function onDeleted() {
  if (!deleteRefused) actionMessage.value = t("maintenance.copies.deleteStarted");
  await load();
}
const deleteSummary = computed(() =>
  deleteTarget.value
    ? t("maintenance.copies.deleteSummary", {
        date: formatDateTime(deleteTarget.value.snapshot_time ?? deleteTarget.value.created_at, locale.value),
        name: props.stackName,
      })
    : "",
);
const live = (c: RetentionCopy) => c.status === "ok" || c.status === "meta_pending";
</script>

<template>
  <div class="space-y-6" data-testid="stack-retention">
    <UiAlert v-if="loadError" variant="error">
      <p>{{ loadError }}</p>
      <UiButton class="mt-3" variant="secondary" size="sm" @click="refresh">{{ t("common.retry") }}</UiButton>
    </UiAlert>

    <section
      class="space-y-4 rounded-xl border border-border bg-card p-5"
      aria-labelledby="retention-title"
    >
      <div>
        <h3 id="retention-title" class="flex items-center gap-2 text-lg font-semibold">
          <ShieldCheck class="size-5 text-muted-foreground" aria-hidden="true" />
          {{ t("maintenance.retention.title") }}
        </h3>
        <p class="mt-1 max-w-3xl text-sm text-muted-foreground">{{ t("maintenance.retention.intro") }}</p>
        <p class="mt-1 max-w-3xl text-sm text-muted-foreground" data-testid="retention-periods-hint">
          {{ t("maintenance.retention.periodsHint") }}
        </p>
        <p class="mt-1 max-w-3xl text-sm text-muted-foreground">{{ t("maintenance.retention.alwaysKept") }}</p>
      </div>
      <p v-if="retention" class="text-sm" data-testid="retention-source">
        {{ retention.source === "stack" ? t("maintenance.retention.sourceStack") : t("maintenance.retention.sourceDefault") }}
        {{ t("maintenance.retention.defaultIs", { summary: defaultSummary }) }}
      </p>

      <form v-if="admin" class="space-y-4" novalidate @submit.prevent="save()">
        <label class="flex items-center gap-2 text-sm">
          <input v-model="useDefault" type="checkbox" class="size-4" data-testid="retention-use-default" />
          {{ t("maintenance.retention.useDefault") }}
        </label>
        <div v-if="!useDefault" class="grid gap-3 sm:grid-cols-5">
          <UiInput
            v-for="f in COUNT_FIELDS"
            :key="f"
            v-model="form[f]"
            :label="t(`maintenance.retention.fields.${f}`)"
            :hint="t('maintenance.retention.fieldHint')"
            inputmode="numeric"
            :data-testid="`retention-${f}`"
          />
        </div>
        <UiAlert v-if="invalid" variant="error" data-testid="retention-invalid">{{ t("maintenance.retention.invalid") }}</UiAlert>
        <div v-if="preview && !invalid" class="space-y-1 text-sm" data-testid="retention-preview" aria-live="polite">
          <p class="font-medium">{{ t("maintenance.retention.previewTitle") }}</p>
          <p>{{ t("maintenance.retention.preview", { keep: preview.keep.length, forget: preview.forget.length }) }}</p>
          <p v-if="preview.deferred.length">{{ t("maintenance.retention.previewDeferred", { n: preview.deferred.length }) }}</p>
          <p v-if="preview.newly_forgotten.length" class="text-warning-ink" data-testid="retention-newly">
            <TriangleAlert class="inline size-4" aria-hidden="true" />
            {{ t("maintenance.retention.newlyForgotten", { n: preview.newly_forgotten.length }) }}
          </p>
          <details v-if="preview.forget.length">
            <summary class="cursor-pointer">{{ t("maintenance.retention.previewList") }}</summary>
            <ul class="mt-1 list-disc pl-5" data-testid="retention-preview-list">
              <li v-for="id in preview.forget" :key="id">{{ copyDate(id) }}</li>
            </ul>
          </details>
        </div>
        <div class="flex flex-wrap gap-2">
          <UiButton type="submit" :loading="saving" :disabled="invalid" data-testid="retention-save">
            {{ t("maintenance.retention.save") }}
          </UiButton>
          <UiButton variant="secondary" :loading="applying" data-testid="retention-apply" @click="applyNow">
            <Play class="size-4" aria-hidden="true" />
            {{ t("maintenance.retention.apply") }}
          </UiButton>
        </div>
        <p class="text-xs text-muted-foreground">{{ t("maintenance.retention.applyIntro") }}</p>
        <UiAlert v-if="saveMessage" variant="success" data-testid="retention-saved">{{ saveMessage }}</UiAlert>
        <UiAlert v-if="saveError" variant="error" data-testid="retention-error">{{ saveError }}</UiAlert>
        <UiAlert v-if="applied" variant="info" data-testid="retention-applied">
          <p>{{ t("maintenance.retention.applied") }}</p>
          <RouterLink :to="{ name: 'operation', params: { id: applied } }" class="text-primary underline">
            {{ t("maintenance.retention.openOperation") }}
          </RouterLink>
        </UiAlert>
      </form>
      <p v-else-if="retention" class="text-sm" data-testid="retention-readonly">
        {{ t("maintenance.retention.summary", { ...retention.policy }) }}
      </p>
    </section>

    <section aria-labelledby="retention-copies-title" class="space-y-2">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <h3 id="retention-copies-title" class="flex items-center gap-2 text-lg font-semibold">
          <Archive class="size-5 text-muted-foreground" aria-hidden="true" />
          {{ t("maintenance.copies.title") }}
        </h3>
        <label class="flex items-center gap-2 text-sm">
          <input v-model="showRemoved" type="checkbox" class="size-4" data-testid="copies-show-removed" />
          {{ t("maintenance.copies.showRemoved") }}
        </label>
      </div>
      <UiAlert v-if="actionError" variant="error" data-testid="copies-action-error">{{ actionError }}</UiAlert>
      <UiAlert v-if="actionMessage" variant="info">{{ actionMessage }}</UiAlert>
      <p v-if="copies === null && !loadError" role="status" class="text-sm text-muted-foreground">{{ t("common.loading") }}</p>
      <p v-else-if="copies && copies.length === 0" class="text-sm text-muted-foreground">{{ t("maintenance.copies.empty") }}</p>
      <div v-else-if="copies" class="overflow-x-auto rounded-xl border border-border bg-card">
        <table class="w-full min-w-[44rem] text-left text-sm" data-testid="retention-copies">
          <thead class="border-b border-border text-xs text-muted-foreground uppercase">
            <tr>
              <th scope="col" class="px-4 py-2.5 font-medium">{{ t("maintenance.copies.columns.date") }}</th>
              <th scope="col" class="px-4 py-2.5 font-medium">{{ t("maintenance.copies.columns.kind") }}</th>
              <th scope="col" class="px-4 py-2.5 font-medium">{{ t("maintenance.copies.columns.kept") }}</th>
              <th v-if="admin" scope="col" class="px-4 py-2.5 font-medium">{{ t("maintenance.copies.columns.actions") }}</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-border">
            <tr v-for="c in copies" :key="c.id" :data-testid="`retention-copy-${c.id}`">
              <td class="px-4 py-2.5 whitespace-nowrap">{{ formatDateTime(c.snapshot_time ?? c.created_at, locale) }}</td>
              <td class="px-4 py-2.5">{{ kindLabel(c.kind) }}</td>
              <td class="space-y-1 px-4 py-2.5">
                <div class="flex flex-wrap gap-1">
                  <UiBadge v-for="r in reasons(c)" :key="r" tone="success" data-testid="copy-reason">{{ r }}</UiBadge>
                  <UiBadge v-if="c.retention_state === 'to_forget'" tone="warning" :icon="Trash2" data-testid="copy-to-forget">
                    {{ t("maintenance.copies.toForget") }}
                  </UiBadge>
                  <UiBadge v-if="c.retention_state === 'deferred'" tone="info">{{ t("maintenance.copies.deferred") }}</UiBadge>
                  <UiBadge v-if="!c.complete" tone="warning" :icon="TriangleAlert">{{ t("maintenance.copies.incomplete") }}</UiBadge>
                  <UiBadge v-if="c.status === 'meta_pending'" tone="info">{{ t("maintenance.copies.metaPending") }}</UiBadge>
                  <UiBadge v-if="c.status === 'missing'" tone="danger" :icon="TriangleAlert" data-testid="copy-missing">
                    {{ t("maintenance.copies.missing") }}
                  </UiBadge>
                  <UiBadge v-if="c.status === 'forget_pending'" tone="neutral">{{ t("maintenance.copies.forgetPending") }}</UiBadge>
                  <UiBadge v-if="c.status === 'forgotten'" tone="neutral" data-testid="copy-forgotten">
                    {{ t("maintenance.copies.forgotten", { date: formatDateTime(c.forgotten_at, locale) }) }}
                  </UiBadge>
                  <UiBadge v-if="c.warnings?.includes('copy_time_mismatch')" tone="warning">{{ t("maintenance.copies.timeMismatch") }}</UiBadge>
                </div>
                <p v-if="c.pin_note" class="text-xs text-muted-foreground">{{ c.pin_note }}</p>
              </td>
              <td v-if="admin" class="px-4 py-2.5 whitespace-nowrap">
                <template v-if="live(c)">
                  <UiButton v-if="!c.pinned" size="sm" variant="ghost" :data-testid="`copy-pin-${c.id}`" @click="askPin(c)">
                    <Pin class="size-4" aria-hidden="true" />{{ t("maintenance.copies.pin") }}
                  </UiButton>
                  <UiButton v-else size="sm" variant="ghost" :data-testid="`copy-unpin-${c.id}`" @click="unpin(c)">
                    <PinOff class="size-4" aria-hidden="true" />{{ t("maintenance.copies.unpin") }}
                  </UiButton>
                  <UiButton size="sm" variant="ghost" :data-testid="`copy-delete-${c.id}`" @click="askDelete(c)">
                    <Trash2 class="size-4" aria-hidden="true" />{{ t("maintenance.copies.delete") }}
                  </UiButton>
                </template>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>

    <TypedNameDialog
      v-model:open="typedOpen"
      :name="stackName"
      :title="t('maintenance.retention.typedTitle', { name: stackName })"
      :description="t('maintenance.retention.typedIntro')"
      :typed-label="t('maintenance.retention.typedLabel', { name: stackName })"
      :mismatch-text="t('maintenance.retention.typedMismatch', { name: stackName })"
      :confirm-label="t('maintenance.retention.typedConfirm')"
      @confirm="save"
    />
    <UiDialog v-model:open="pinOpen" :title="t('maintenance.copies.pinTitle')" :description="t('maintenance.copies.pinIntro')">
      <form class="space-y-4" novalidate @submit.prevent="pin">
        <UiInput v-model="pinNote" :label="t('maintenance.copies.pinNote')" :hint="t('maintenance.copies.pinNoteHint')" maxlength="200" data-testid="pin-note" />
        <UiAlert v-if="pinError" variant="error" data-testid="pin-error">{{ pinError }}</UiAlert>
        <div class="flex justify-end gap-2">
          <UiButton variant="secondary" @click="pinOpen = false">{{ t("common.cancel") }}</UiButton>
          <UiButton type="submit" :loading="pinning" data-testid="pin-save">{{ t("maintenance.copies.pinSave") }}</UiButton>
        </div>
      </form>
    </UiDialog>
    <TypedNameDialog
      v-model:open="deleteTypedOpen"
      :name="stackName"
      :title="t('maintenance.copies.deleteTitle', { name: stackName })"
      :description="t('maintenance.copies.deleteIntro')"
      :typed-label="t('maintenance.copies.deleteLabel', { name: stackName })"
      :mismatch-text="t('maintenance.copies.deleteMismatch', { name: stackName })"
      :confirm-label="t('maintenance.copies.deleteConfirm')"
      @confirm="onDeleteTyped"
    />
    <StepUpDialog
      v-model:open="deleteStepOpen"
      :summary="deleteSummary"
      :action="deleteCopy"
      :confirm-label="t('maintenance.copies.delete')"
      danger
      @done="onDeleted"
    />
  </div>
</template>
