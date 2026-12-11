<script setup lang="ts">
import { CircleAlert, CircleCheck, DatabaseBackup, RefreshCw, Scale } from "@lucide/vue";
import { computed, onMounted, ref } from "vue";
import { useI18n } from "vue-i18n";
import { recoveryApi } from "@/api/endpoints";
import type { CatalogCopyResult, CatalogCopyState, CatalogTargetState, RecoveryReport } from "@/api/types";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiBadge from "@/components/ui/UiBadge.vue";
import UiButton from "@/components/ui/UiButton.vue";
import { useLocale } from "@/i18n";
import { errorKey } from "@/lib/errors";
import { formatDateTime } from "@/lib/format";

/**
 * Settings → Catalog copy (admins only): the last copy on each destination, "copy now", and the
 * comparison of the catalog with the repositories. The catalog copy is what rebuilds this
 * central after a loss, so a failing destination is shown here, not only in the audit log.
 */
const { t } = useI18n();
const { locale } = useLocale();

/** Machine codes of a failed catalog copy and their messages. */
const CODES: Record<string, string> = {
  catalog_not_found: "recovery.panel.errors.missing",
  master_key_wrong: "recovery.panel.errors.keyWrong",
  repository_locked: "recovery.panel.errors.locked",
  destination_unreachable: "recovery.panel.errors.unreachable",
  destination_invalid: "recovery.panel.errors.invalid",
  kind_unsupported: "recovery.panel.errors.kind",
  catalog_unknown_table: "recovery.panel.errors.export",
  catalog_no_schema: "recovery.panel.errors.export",
  catalog_export_failed: "recovery.panel.errors.export",
  catalog_copy_failed: "recovery.panel.errors.general",
};
const DIFFERENCES = [
  "repository_missing",
  "repository_unreadable",
  "repository_unknown",
  "snapshot_missing",
  "snapshot_unknown",
  "destination_not_checked",
];

const copyState = ref<CatalogCopyState | null>(null);
const report = ref<RecoveryReport | null>(null);
const loadError = ref("");
const copyBusy = ref(false);
const compareBusy = ref(false);
const message = ref<{ ok: boolean; text: string } | null>(null);

const targets = computed(() =>
  Object.entries(copyState.value?.state.targets ?? {})
    .map(([key, value]) => ({ key, ...value }))
    .sort((a, b) => a.label.localeCompare(b.label)),
);
const generalError = computed(() => copyState.value?.state.last_error ?? null);

async function load() {
  try {
    const [state, last] = await Promise.all([recoveryApi.catalog(), recoveryApi.report()]);
    copyState.value = state;
    report.value = last.report;
    loadError.value = "";
  } catch (err) {
    loadError.value = t(errorKey(err));
  }
}
onMounted(load);

const date = (value: string | null | undefined) => formatDateTime(value, locale.value);
const codeText = (code: string | null) => t((code && CODES[code]) || "recovery.panel.errors.general");
const differenceText = (kind: string) => (DIFFERENCES.includes(kind) ? t(`recovery.difference.${kind}`) : kind);

function summary(results: CatalogCopyResult[]): { ok: boolean; text: string } {
  if (!results.length) return { ok: true, text: t("recovery.panel.nothingToCopy") };
  const failed = results.filter((r) => !r.ok).length;
  if (!failed) return { ok: true, text: t("recovery.panel.copied", { n: results.length }) };
  return { ok: false, text: t("recovery.panel.copyFailed", { failed, n: results.length }) };
}

async function copy(recreate?: string) {
  copyBusy.value = true;
  message.value = null;
  try {
    message.value = summary((await recoveryApi.copy(recreate)).results);
  } catch (err) {
    message.value = { ok: false, text: t(errorKey(err)) };
  } finally {
    copyBusy.value = false;
  }
  await load();
}

async function compare() {
  compareBusy.value = true;
  try {
    report.value = (await recoveryApi.compare()).report;
  } catch (err) {
    message.value = { ok: false, text: t(errorKey(err)) };
  } finally {
    compareBusy.value = false;
  }
}

function lastCopy(target: CatalogTargetState): string {
  return target.last_success_at ? t("recovery.panel.lastCopy", { date: date(target.last_success_at) }) : t("recovery.panel.never");
}
</script>

<template>
  <section
    class="space-y-4 rounded-xl border border-zinc-200 bg-white p-5 dark:border-zinc-800 dark:bg-zinc-900"
    aria-labelledby="catalog-title"
    data-testid="catalog-panel"
  >
    <div>
      <h2 id="catalog-title" class="flex items-center gap-2 text-lg font-semibold">
        <DatabaseBackup class="size-5" aria-hidden="true" />
        {{ t("recovery.panel.title") }}
      </h2>
      <p class="mt-1 text-sm text-zinc-600 dark:text-zinc-400">{{ t("recovery.panel.intro") }}</p>
    </div>

    <UiAlert v-if="loadError" variant="error">{{ loadError }}</UiAlert>
    <p v-else-if="!copyState" role="status" class="text-sm text-zinc-600 dark:text-zinc-400">{{ t("common.loading") }}</p>
    <template v-else>
      <UiAlert v-if="generalError" variant="error" data-testid="catalog-general-error">{{ codeText(generalError.code) }}</UiAlert>
      <p v-if="!targets.length" class="text-sm text-zinc-700 dark:text-zinc-300" data-testid="catalog-no-targets">
        {{ t("recovery.panel.noTargets") }}
      </p>
      <ul v-else class="space-y-2" data-testid="catalog-targets">
        <li
          v-for="target in targets"
          :key="target.key"
          class="space-y-1 rounded-lg border border-zinc-200 px-3 py-2 text-sm dark:border-zinc-800"
          :data-testid="`catalog-target-${target.key}`"
        >
          <div class="flex flex-wrap items-center gap-2">
            <span class="font-medium">{{ target.label }}</span>
            <UiBadge v-if="target.ok" tone="success" :icon="CircleCheck">{{ t("recovery.panel.ok") }}</UiBadge>
            <UiBadge v-else tone="danger" :icon="CircleAlert">{{ t("recovery.panel.failed") }}</UiBadge>
          </div>
          <p class="text-zinc-600 dark:text-zinc-400">{{ lastCopy(target) }}</p>
          <template v-if="!target.ok">
            <p class="text-red-700 dark:text-red-400">
              {{ t("recovery.panel.failedAt", { date: date(target.at) }) }} {{ codeText(target.code) }}
            </p>
            <div v-if="target.code === 'catalog_not_found'" class="space-y-2">
              <UiAlert variant="warning">{{ t("recovery.panel.recreateWarning") }}</UiAlert>
              <UiButton size="sm" variant="secondary" :loading="copyBusy" data-testid="catalog-recreate" @click="copy(target.key)">
                {{ t("recovery.panel.recreate") }}
              </UiButton>
            </div>
          </template>
        </li>
      </ul>
      <p class="text-xs text-zinc-600 dark:text-zinc-400">
        {{ t("recovery.panel.keep", { n: copyState.keep }) }}
        <span v-if="copyState.pending"> {{ t("recovery.panel.pending") }}</span>
      </p>
      <UiAlert v-if="message" :variant="message.ok ? 'success' : 'error'" data-testid="catalog-message">{{ message.text }}</UiAlert>
      <UiButton :loading="copyBusy" data-testid="catalog-copy" @click="copy()">
        <RefreshCw class="size-4" aria-hidden="true" />
        {{ t("recovery.panel.copyNow") }}
      </UiButton>

      <section class="space-y-2 border-t border-zinc-200 pt-4 dark:border-zinc-800" aria-labelledby="catalog-report" data-testid="catalog-report">
        <h3 id="catalog-report" class="text-base font-semibold">{{ t("recovery.reportTitle") }}</h3>
        <p v-if="!report" class="text-sm text-zinc-700 dark:text-zinc-300">{{ t("recovery.panel.noReport") }}</p>
        <template v-else>
          <p class="text-sm text-zinc-600 dark:text-zinc-400">{{ t("recovery.panel.reportDate", { date: date(report.created_at) }) }}</p>
          <UiAlert v-if="!report.catalog_checked" variant="info">{{ t("recovery.catalogNotChecked") }}</UiAlert>
          <ul class="list-disc space-y-1 pl-5 text-sm">
            <li v-for="d in report.destinations" :key="d.label">
              {{ d.checked ? t("recovery.destinationChecked", { name: d.label, found: d.repositories, readable: d.readable }) : t("recovery.destinationNotChecked", { name: d.label }) }}
            </li>
          </ul>
          <p v-if="!report.differences.length" class="text-sm">{{ t("recovery.noDifferences") }}</p>
          <ul v-else class="space-y-1 text-sm" data-testid="catalog-differences">
            <li
              v-for="(d, i) in report.differences"
              :key="i"
              class="rounded-md border border-amber-300 bg-amber-50 px-3 py-2 dark:border-amber-700 dark:bg-amber-950/40"
            >
              {{ differenceText(d.kind) }}
              <span v-if="d.repository_id" class="font-mono text-xs"> · {{ d.repository_id }}</span>
              <span v-if="d.count" class="text-xs"> · {{ t("recovery.copies", { n: d.count }) }}</span>
            </li>
          </ul>
        </template>
        <UiButton variant="secondary" size="sm" :loading="compareBusy" data-testid="catalog-compare" @click="compare">
          <Scale class="size-4" aria-hidden="true" />
          {{ t("recovery.panel.compare") }}
        </UiButton>
      </section>
    </template>
  </section>
</template>
