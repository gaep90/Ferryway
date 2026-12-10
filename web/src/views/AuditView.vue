<script setup lang="ts">
import { Ban, ChevronLeft, ChevronRight, CircleCheck, CircleX, FileDown, Filter, RotateCcw } from "@lucide/vue";
import { computed, onMounted, reactive, ref } from "vue";
import { useI18n } from "vue-i18n";
import { AUDIT_PAGE_SIZE, auditApi } from "@/api/endpoints";
import type { AuditEntry, AuditFilters, AuditOutcome } from "@/api/types";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiBadge from "@/components/ui/UiBadge.vue";
import UiButton from "@/components/ui/UiButton.vue";
import UiInput from "@/components/ui/UiInput.vue";
import UiSelect from "@/components/ui/UiSelect.vue";
import { useLocale } from "@/i18n";
import { saveBlob } from "@/lib/download";
import { errorKey } from "@/lib/errors";
import { formatDateTime, formatNumber } from "@/lib/format";

const { t } = useI18n();
const { locale } = useLocale();

const form = reactive({ actor: "", action: "", outcome: "", from: "", to: "" });
const applied = ref<AuditFilters>({});
const page = ref(1);
const entries = ref<AuditEntry[]>([]);
const total = ref<number | null>(null);
const loading = ref(false);
const error = ref("");
const formError = ref("");
const exporting = ref<"" | "csv" | "json">("");
const exportError = ref("");

const outcomes: AuditOutcome[] = ["success", "failure", "denied"];
const outcomeOptions = computed(() => [
  { value: "", label: t("audit.filters.any") },
  ...outcomes.map((o) => ({ value: o, label: t(`audit.outcome.${o}`) })),
]);
const pages = computed(() => (total.value === null ? null : Math.max(1, Math.ceil(total.value / AUDIT_PAGE_SIZE))));
const hasNext = computed(() =>
  pages.value === null ? entries.value.length === AUDIT_PAGE_SIZE : page.value < pages.value,
);

/** A day picked in the form, as an ISO instant at the start (or end) of that local day. */
function dayBound(day: string, end: boolean): string | undefined {
  if (!day) return undefined;
  const d = new Date(`${day}T00:00:00`);
  if (Number.isNaN(d.getTime())) return undefined;
  if (end) d.setDate(d.getDate() + 1);
  return d.toISOString();
}

async function load() {
  loading.value = true;
  error.value = "";
  try {
    const res = await auditApi.list(applied.value, page.value);
    entries.value = res.items;
    total.value = res.total;
  } catch (err) {
    error.value = t(errorKey(err));
  } finally {
    loading.value = false;
  }
}
onMounted(load);

function apply() {
  formError.value = "";
  if (form.from && form.to && form.from > form.to) {
    formError.value = t("errors.dateRange");
    return;
  }
  applied.value = {
    actor: form.actor,
    action: form.action,
    outcome: form.outcome as AuditOutcome | "",
    from: dayBound(form.from, false),
    to: dayBound(form.to, true),
  };
  page.value = 1;
  void load();
}

function reset() {
  Object.assign(form, { actor: "", action: "", outcome: "", from: "", to: "" });
  apply();
}

function goTo(next: number) {
  page.value = next;
  void load();
}

async function exportAs(format: "csv" | "json") {
  exporting.value = format;
  exportError.value = "";
  try {
    const blob = await auditApi.export(applied.value, format);
    const stamp = new Date().toISOString().slice(0, 10);
    saveBlob(blob, `ferryway-audit-${stamp}.${format}`);
  } catch (err) {
    exportError.value = t(errorKey(err));
  } finally {
    exporting.value = "";
  }
}

const outcomeStyle = {
  success: { tone: "success", icon: CircleCheck },
  failure: { tone: "danger", icon: CircleX },
  denied: { tone: "warning", icon: Ban },
} as const;

function actorLabel(e: AuditEntry): string {
  if (e.actor === "system") return t("audit.system");
  return e.actor_name || e.actor;
}
</script>

<template>
  <section class="space-y-5">
    <div class="flex flex-wrap items-end justify-between gap-3">
      <div>
        <h1 class="text-2xl font-semibold">{{ t("audit.title") }}</h1>
        <p class="mt-1 text-sm text-zinc-600 dark:text-zinc-400">{{ t("audit.intro") }}</p>
      </div>
      <div class="flex flex-wrap gap-2">
        <UiButton variant="secondary" :loading="exporting === 'csv'" data-testid="export-csv" @click="exportAs('csv')">
          <FileDown class="size-4" aria-hidden="true" />
          {{ t("audit.export.csv") }}
        </UiButton>
        <UiButton variant="secondary" :loading="exporting === 'json'" data-testid="export-json" @click="exportAs('json')">
          <FileDown class="size-4" aria-hidden="true" />
          {{ t("audit.export.json") }}
        </UiButton>
      </div>
    </div>
    <UiAlert v-if="exportError" variant="error">{{ exportError }}</UiAlert>

    <form
      class="grid gap-4 rounded-xl border border-zinc-200 bg-white p-4 sm:grid-cols-2 lg:grid-cols-5 dark:border-zinc-800 dark:bg-zinc-900"
      :aria-label="t('audit.filters.title')"
      novalidate
      @submit.prevent="apply"
    >
      <UiInput v-model="form.actor" :label="t('audit.filters.actor')" autocomplete="off" />
      <UiInput v-model="form.action" :label="t('audit.filters.action')" :placeholder="t('audit.filters.actionExample')" autocomplete="off" />
      <UiSelect v-model="form.outcome" :label="t('audit.filters.outcome')" :options="outcomeOptions" />
      <UiInput v-model="form.from" type="date" :label="t('audit.filters.from')" />
      <UiInput v-model="form.to" type="date" :label="t('audit.filters.to')" :error="formError" />
      <div class="flex flex-wrap gap-2 sm:col-span-2 lg:col-span-5">
        <UiButton type="submit" size="sm">
          <Filter class="size-4" aria-hidden="true" />
          {{ t("audit.filters.apply") }}
        </UiButton>
        <UiButton variant="ghost" size="sm" @click="reset">
          <RotateCcw class="size-4" aria-hidden="true" />
          {{ t("audit.filters.reset") }}
        </UiButton>
      </div>
    </form>

    <UiAlert v-if="error" variant="error">
      <p>{{ error }}</p>
      <UiButton class="mt-3" variant="secondary" size="sm" @click="load">{{ t("common.retry") }}</UiButton>
    </UiAlert>
    <p v-else-if="loading && entries.length === 0" role="status" class="text-sm text-zinc-600 dark:text-zinc-400">
      {{ t("common.loading") }}
    </p>
    <p v-else-if="entries.length === 0" class="text-sm text-zinc-600 dark:text-zinc-400" data-testid="audit-empty">
      {{ t("audit.empty") }}
    </p>

    <template v-else>
      <div class="overflow-x-auto rounded-xl border border-zinc-200 bg-white dark:border-zinc-800 dark:bg-zinc-900">
        <table class="w-full min-w-[56rem] text-left text-sm" :aria-busy="loading" data-testid="audit-table">
          <thead class="border-b border-zinc-200 text-xs text-zinc-600 uppercase dark:border-zinc-800 dark:text-zinc-400">
            <tr>
              <th scope="col" class="px-4 py-2.5 font-medium">{{ t("audit.columns.at") }}</th>
              <th scope="col" class="px-4 py-2.5 font-medium">{{ t("audit.columns.actor") }}</th>
              <th scope="col" class="px-4 py-2.5 font-medium">{{ t("audit.columns.action") }}</th>
              <th scope="col" class="px-4 py-2.5 font-medium">{{ t("audit.columns.target") }}</th>
              <th scope="col" class="px-4 py-2.5 font-medium">{{ t("audit.columns.ip") }}</th>
              <th scope="col" class="px-4 py-2.5 font-medium">{{ t("audit.columns.outcome") }}</th>
              <th scope="col" class="px-4 py-2.5 font-medium">{{ t("audit.columns.detail") }}</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-zinc-200 dark:divide-zinc-800">
            <tr v-for="e in entries" :key="e.id" class="align-middle">
              <td class="px-4 py-2.5 whitespace-nowrap">{{ formatDateTime(e.at, locale) }}</td>
              <td class="px-4 py-2.5">{{ actorLabel(e) }}</td>
              <td class="px-4 py-2.5 font-mono text-xs">{{ e.action }}</td>
              <td class="px-4 py-2.5 break-all">{{ e.target || "–" }}</td>
              <td class="px-4 py-2.5 font-mono text-xs">{{ e.ip || "–" }}</td>
              <td class="px-4 py-2.5">
                <UiBadge :tone="outcomeStyle[e.outcome]?.tone ?? 'neutral'" :icon="outcomeStyle[e.outcome]?.icon">
                  {{ outcomes.includes(e.outcome) ? t(`audit.outcome.${e.outcome}`) : e.outcome }}
                </UiBadge>
              </td>
              <td class="px-4 py-2.5">
                <details v-if="e.detail && Object.keys(e.detail).length">
                  <summary class="cursor-pointer text-teal-800 dark:text-teal-300">{{ t("audit.showDetail") }}</summary>
                  <pre class="mt-2 max-w-md overflow-x-auto rounded bg-zinc-100 p-2 text-xs dark:bg-zinc-800">{{
                    JSON.stringify(e.detail, null, 2)
                  }}</pre>
                </details>
                <span v-else class="text-zinc-500">–</span>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <nav class="flex flex-wrap items-center justify-between gap-3 text-sm" :aria-label="t('audit.pagination')">
        <span class="text-zinc-600 dark:text-zinc-400">
          <template v-if="pages !== null && total !== null">
            {{ t("audit.pageOf", { page, pages }) }} · {{ t("audit.total", { n: formatNumber(total, locale) }) }}
          </template>
          <template v-else>{{ t("audit.page", { page }) }}</template>
        </span>
        <div class="flex gap-2">
          <UiButton variant="secondary" size="sm" :disabled="page <= 1 || loading" @click="goTo(page - 1)">
            <ChevronLeft class="size-4" aria-hidden="true" />
            {{ t("audit.previous") }}
          </UiButton>
          <UiButton variant="secondary" size="sm" :disabled="!hasNext || loading" data-testid="audit-next" @click="goTo(page + 1)">
            {{ t("audit.next") }}
            <ChevronRight class="size-4" aria-hidden="true" />
          </UiButton>
        </div>
      </nav>
    </template>
  </section>
</template>
