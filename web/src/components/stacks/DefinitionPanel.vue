<script setup lang="ts">
import { Download, Eye, EyeOff, FileDiff, FileText, LoaderCircle, RefreshCw } from "@lucide/vue";
import { computed, onBeforeUnmount, onMounted, reactive, ref } from "vue";
import { useI18n } from "vue-i18n";
import { definitionsApi, operationsApi, stacksApi } from "@/api/endpoints";
import type { DefinitionContent, DefinitionDiff, DefinitionVersion, StackDetail } from "@/api/types";
import StepUpDialog from "@/components/StepUpDialog.vue";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiButton from "@/components/ui/UiButton.vue";
import UiSelect from "@/components/ui/UiSelect.vue";
import { useLocale } from "@/i18n";
import { saveBlob } from "@/lib/download";
import { errorKey } from "@/lib/errors";
import { formatDateTime } from "@/lib/format";
import { agentOutdated, diffLineKind, formatBytes, isFinished, OPERATION_POLL_MS, stackKind } from "@/lib/stacks";
import DriftBadge from "./DriftBadge.vue";

/**
 * Saved definitions of a stack (administrators only; the parent never renders it for observers).
 * Views and diffs come masked from the central. Content shown in clear lives only in this
 * component: it is dropped by "Hide", by opening another version, and when the component
 * unmounts (leaving the tab or the page).
 */
const props = defineProps<{ stack: StackDetail }>();
const emit = defineEmits<{ refresh: [] }>();
const { t } = useI18n();
const { locale } = useLocale();

const versions = ref<DefinitionVersion[]>([]);
const versionsLoaded = ref(false);
const versionsError = ref("");

async function loadVersions() {
  try {
    versions.value = [...(await definitionsApi.list(props.stack.id))].sort((a, b) => b.version - a.version);
    versionsLoaded.value = true;
    versionsError.value = "";
  } catch (err) {
    versionsError.value = t(errorKey(err));
  }
}
onMounted(loadVersions);

const sourceText = computed(() => {
  switch (props.stack.definition_source) {
    case "portainer":
      return t("stack.definition.sources.portainer");
    case "compose_files":
      return t("stack.definition.sources.compose_files");
    case "docker":
      return t("stack.definition.sources.docker");
    default:
      return t("common.unknown");
  }
});

function sourceLabel(source: string | null | undefined): string {
  if (source === "portainer") return t("stack.definition.sources.portainer");
  if (source === "compose_files") return t("stack.definition.sources.compose_files");
  if (source === "docker") return t("stack.definition.sources.docker");
  return t("common.unknown");
}

function partName(name: string): string {
  if (name === "docker") return t("stack.definition.parts.docker");
  if (name === "portainer") return t("stack.definition.parts.portainer");
  return name;
}

// Read now: a fast read operation, followed until it ends.
const read = reactive({ busy: false, message: null as { ok: boolean; text: string } | null });
let readTimer: ReturnType<typeof setTimeout> | undefined;
let unmounted = false;

async function readNow() {
  read.busy = true;
  read.message = null;
  try {
    const { operation_id: id } = await stacksApi.readDefinition(props.stack.id);
    await follow(id);
  } catch (err) {
    read.busy = false;
    read.message = { ok: false, text: t(errorKey(err, "nodeOperation")) };
  }
}

async function follow(id: string) {
  if (unmounted) return;
  let op;
  try {
    op = await operationsApi.get(id);
  } catch (err) {
    read.busy = false;
    read.message = { ok: false, text: t(errorKey(err)) };
    return;
  }
  if (!isFinished(op.status)) {
    readTimer = setTimeout(() => void follow(id), OPERATION_POLL_MS);
    return;
  }
  read.busy = false;
  if (op.status === "succeeded") {
    read.message = { ok: true, text: t("stack.definition.readDone") };
    emit("refresh");
    await loadVersions();
  } else if (agentOutdated(op.detail)) {
    read.message = { ok: false, text: t("errors.agentOutdated") };
  } else if (typeof op.detail === "string" && op.detail.startsWith("definition_too_large")) {
    read.message = { ok: false, text: t("errors.definitionTooLarge") };
  } else if (op.status === "failed" || op.status === "unknown") {
    read.message = { ok: false, text: t("stack.definition.readFailed") };
  } else {
    read.message = { ok: false, text: t("stack.definition.readCancelled", { status: op.status }) };
  }
}

onBeforeUnmount(() => {
  unmounted = true;
  clearTimeout(readTimer);
  shown.value = null;
});

// What is shown below the list: a masked view, a masked diff, or the content in clear.
type Shown =
  | { mode: "view"; version: number; content: DefinitionContent }
  | { mode: "diff"; version: number; against: number; diff: DefinitionDiff }
  | { mode: "clear"; version: number; content: DefinitionContent };
const shown = ref<Shown | null>(null);
const shownError = ref("");
const loadingShown = ref(false);

async function view(version: number) {
  shown.value = null;
  shownError.value = "";
  loadingShown.value = true;
  try {
    shown.value = { mode: "view", version, content: await definitionsApi.view(props.stack.id, version) };
  } catch (err) {
    shownError.value = t(errorKey(err));
  } finally {
    loadingShown.value = false;
  }
}

const compareAgainst = ref("");

function previousOf(version: number): number | null {
  const older = versions.value.filter((v) => v.version < version).map((v) => v.version);
  return older.length ? Math.max(...older) : null;
}

async function compare(version: number, against: number | null = previousOf(version)) {
  if (against === null) return;
  shown.value = null;
  shownError.value = "";
  loadingShown.value = true;
  compareAgainst.value = String(against);
  try {
    shown.value = { mode: "diff", version, against, diff: await definitionsApi.diff(props.stack.id, version, against) };
  } catch (err) {
    shownError.value = t(errorKey(err));
  } finally {
    loadingShown.value = false;
  }
}

const againstOptions = computed(() => {
  const current = shown.value?.mode === "diff" ? shown.value.version : null;
  return versions.value
    .filter((v) => v.version !== current)
    .map((v) => ({ value: String(v.version), label: t("stack.definition.columns.version") + " " + v.version }));
});

function onAgainstChange(value: string) {
  if (shown.value?.mode === "diff" && value) void compare(shown.value.version, Number(value));
}

const diffEmpty = computed(
  () => shown.value?.mode === "diff" && shown.value.diff.parts.every((p) => !p.diff || p.diff.trim() === ""),
);

function hide() {
  shown.value = null;
}

// Step-up for the content in clear and for the download.
const stepUp = reactive({
  open: false,
  summary: "",
  confirmLabel: "",
  action: async (_code: string): Promise<void> => {},
});

function askReveal(version: number) {
  shown.value = null;
  Object.assign(stepUp, {
    open: true,
    summary: t("stack.definition.revealSummary", { version, name: props.stack.name }),
    confirmLabel: t("stack.definition.reveal"),
    action: async (code: string) => {
      const content = await definitionsApi.reveal(props.stack.id, version, code);
      if (!unmounted) shown.value = { mode: "clear", version, content };
    },
  });
}

function askDownload(version: number) {
  Object.assign(stepUp, {
    open: true,
    summary: t("stack.definition.downloadSummary", { version, name: props.stack.name }),
    confirmLabel: t("stack.definition.download"),
    action: async (code: string) => {
      const blob = await definitionsApi.download(props.stack.id, version, code);
      saveBlob(blob, `${props.stack.name}-definition-v${version}.zip`);
    },
  });
}

const isContainerUnit = computed(() => stackKind(props.stack) === "container");
</script>

<template>
  <div class="space-y-5" data-testid="definition-panel">
    <p class="max-w-3xl text-sm text-zinc-600 dark:text-zinc-400">
      {{ isContainerUnit ? t("stack.definition.containerIntro") : t("stack.definition.intro") }}
    </p>

    <section class="flex flex-wrap items-end justify-between gap-4 rounded-xl border border-zinc-200 bg-white p-4 dark:border-zinc-800 dark:bg-zinc-900">
      <dl class="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 text-sm">
        <dt class="text-zinc-600 dark:text-zinc-400">{{ t("stack.definition.source") }}</dt>
        <dd class="font-medium" data-testid="definition-source">{{ sourceText }}</dd>
        <dt class="text-zinc-600 dark:text-zinc-400">{{ t("stack.definition.lastRead") }}</dt>
        <dd>{{ stack.definition_read_at ? formatDateTime(stack.definition_read_at, locale) : t("stack.definition.never") }}</dd>
      </dl>
      <UiButton
        variant="secondary"
        size="sm"
        :loading="read.busy"
        :disabled="stack.status === 'missing'"
        data-testid="definition-read"
        @click="readNow"
      >
        <RefreshCw class="size-4" aria-hidden="true" />
        {{ t("stack.definition.readNow") }}
      </UiButton>
      <p v-if="read.busy" role="status" class="flex w-full items-center gap-1.5 text-sm text-zinc-600 dark:text-zinc-400">
        <LoaderCircle class="size-4 animate-spin motion-reduce:animate-none" aria-hidden="true" />
        {{ t("stack.definition.reading") }}
      </p>
      <UiAlert v-if="read.message" class="w-full" :variant="read.message.ok ? 'success' : 'error'" data-testid="definition-read-result">
        {{ read.message.text }}
      </UiAlert>
    </section>

    <section class="space-y-3" aria-labelledby="versions-title">
      <div>
        <h3 id="versions-title" class="text-lg font-semibold">{{ t("stack.definition.versions") }}</h3>
        <p class="mt-1 max-w-3xl text-sm text-zinc-600 dark:text-zinc-400">{{ t("stack.definition.versionsIntro") }}</p>
      </div>
      <UiAlert v-if="versionsError" variant="error">{{ versionsError }}</UiAlert>
      <p v-else-if="!versionsLoaded" role="status" class="text-sm text-zinc-600 dark:text-zinc-400">{{ t("common.loading") }}</p>
      <p v-else-if="versions.length === 0" class="text-sm text-zinc-600 dark:text-zinc-400" data-testid="no-versions">
        {{ t("stack.definition.noVersions") }}
      </p>
      <div v-else class="overflow-x-auto rounded-xl border border-zinc-200 bg-white dark:border-zinc-800 dark:bg-zinc-900">
        <table class="w-full min-w-[48rem] text-left text-sm" data-testid="versions-table">
          <thead class="border-b border-zinc-200 text-xs text-zinc-600 uppercase dark:border-zinc-800 dark:text-zinc-400">
            <tr>
              <th scope="col" class="px-4 py-2.5 font-medium">{{ t("stack.definition.columns.version") }}</th>
              <th scope="col" class="px-4 py-2.5 font-medium">{{ t("stack.definition.columns.source") }}</th>
              <th scope="col" class="px-4 py-2.5 font-medium">{{ t("stack.definition.columns.state") }}</th>
              <th scope="col" class="px-4 py-2.5 font-medium">{{ t("stack.definition.columns.size") }}</th>
              <th scope="col" class="px-4 py-2.5 font-medium">{{ t("stack.definition.columns.created") }}</th>
              <th scope="col" class="px-4 py-2.5"><span class="sr-only">{{ t("nodes.columns.actions") }}</span></th>
            </tr>
          </thead>
          <tbody class="divide-y divide-zinc-200 dark:divide-zinc-800">
            <tr v-for="v in versions" :key="v.version" :data-testid="`version-${v.version}`" class="align-top">
              <th scope="row" class="px-4 py-3 font-medium">{{ v.version }}</th>
              <td class="px-4 py-3">{{ sourceLabel(v.source) }}</td>
              <td class="px-4 py-3"><DriftBadge :state="v.drift ?? 'pending'" :source="v.source" /></td>
              <td class="px-4 py-3 whitespace-nowrap">{{ formatBytes(v.size_bytes, locale) }}</td>
              <td class="px-4 py-3 whitespace-nowrap">{{ formatDateTime(v.created_at, locale) }}</td>
              <td class="px-4 py-3">
                <div class="flex flex-wrap justify-end gap-1.5">
                  <UiButton variant="secondary" size="sm" :data-testid="`view-${v.version}`" @click="view(v.version)">
                    <FileText class="size-4" aria-hidden="true" />
                    {{ t("stack.definition.view") }}
                  </UiButton>
                  <UiButton
                    v-if="previousOf(v.version) !== null"
                    variant="secondary"
                    size="sm"
                    :data-testid="`compare-${v.version}`"
                    @click="compare(v.version)"
                  >
                    <FileDiff class="size-4" aria-hidden="true" />
                    {{ t("stack.definition.compare") }}
                  </UiButton>
                  <UiButton variant="secondary" size="sm" :data-testid="`reveal-${v.version}`" @click="askReveal(v.version)">
                    <Eye class="size-4" aria-hidden="true" />
                    {{ t("stack.definition.reveal") }}
                  </UiButton>
                  <UiButton variant="secondary" size="sm" :data-testid="`download-${v.version}`" @click="askDownload(v.version)">
                    <Download class="size-4" aria-hidden="true" />
                    {{ t("stack.definition.download") }}
                  </UiButton>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>

    <p v-if="loadingShown" role="status" class="text-sm text-zinc-600 dark:text-zinc-400">{{ t("common.loading") }}</p>
    <UiAlert v-if="shownError" variant="error">{{ shownError }}</UiAlert>

    <section v-if="shown" class="space-y-3" aria-labelledby="shown-title" :data-testid="`shown-${shown.mode}`">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <h3 id="shown-title" class="text-lg font-semibold">
          <template v-if="shown.mode === 'view'">{{ t("stack.definition.viewing", { version: shown.version }) }}</template>
          <template v-else-if="shown.mode === 'diff'">
            {{ t("stack.definition.compareTitle", { version: shown.version, against: shown.against }) }}
          </template>
          <template v-else>{{ t("stack.definition.revealedTitle", { version: shown.version }) }}</template>
        </h3>
        <UiButton variant="ghost" size="sm" data-testid="shown-hide" @click="hide">
          <EyeOff class="size-4" aria-hidden="true" />
          {{ t("stack.definition.hide") }}
        </UiButton>
      </div>

      <UiAlert v-if="shown.mode === 'clear'" variant="warning">{{ t("stack.definition.revealedWarning") }}</UiAlert>

      <template v-if="shown.mode === 'diff'">
        <UiSelect
          :model-value="compareAgainst"
          class="max-w-xs"
          :label="t('stack.definition.compareWith', { version: shown.version })"
          :options="againstOptions"
          data-testid="compare-against"
          @update:model-value="onAgainstChange"
        />
        <p class="flex flex-wrap gap-4 text-xs text-zinc-600 dark:text-zinc-400">
          <span><span class="font-mono font-semibold text-emerald-800 dark:text-emerald-300">+</span> {{ t("stack.definition.legendAdded") }}</span>
          <span><span class="font-mono font-semibold text-red-800 dark:text-red-300">-</span> {{ t("stack.definition.legendRemoved") }}</span>
        </p>
        <p v-if="diffEmpty" class="text-sm text-zinc-600 dark:text-zinc-400" data-testid="diff-empty">{{ t("stack.definition.noChanges") }}</p>
        <figure v-for="p in shown.diff.parts" v-else :key="p.name" class="space-y-1">
          <figcaption class="font-mono text-sm font-medium break-all">{{ partName(p.name) }}</figcaption>
          <p v-if="!p.diff || !p.diff.trim()" class="text-sm text-zinc-500">{{ t("stack.definition.unchanged") }}</p>
          <pre
            v-else
            class="max-h-[32rem] overflow-auto rounded-lg border border-zinc-200 bg-zinc-50 p-3 font-mono text-xs leading-relaxed dark:border-zinc-700 dark:bg-zinc-950"
            data-testid="diff-text"
          ><code><span
            v-for="(line, i) in p.diff.split('\n')"
            :key="i"
            :class="[
              'block whitespace-pre-wrap break-all',
              diffLineKind(line) === 'add' ? 'bg-emerald-100 text-emerald-950 dark:bg-emerald-950/60 dark:text-emerald-100' : '',
              diffLineKind(line) === 'del' ? 'bg-red-100 text-red-950 dark:bg-red-950/60 dark:text-red-100' : '',
              diffLineKind(line) === 'hunk' ? 'text-sky-800 dark:text-sky-300' : '',
              diffLineKind(line) === 'meta' ? 'text-zinc-500' : '',
            ]"
            :data-line="diffLineKind(line)"
          >{{ line }}</span></code></pre>
        </figure>
      </template>

      <template v-else>
        <figure v-for="p in shown.content.parts" :key="p.name" class="space-y-1">
          <figcaption class="font-mono text-sm font-medium break-all">{{ partName(p.name) }}</figcaption>
          <pre
            class="max-h-[32rem] overflow-auto rounded-lg border border-zinc-200 bg-zinc-50 p-3 font-mono text-xs leading-relaxed break-all whitespace-pre-wrap dark:border-zinc-700 dark:bg-zinc-950"
            :data-testid="shown.mode === 'clear' ? 'revealed-text' : 'masked-text'"
          ><code>{{ p.content }}</code></pre>
        </figure>
      </template>
    </section>

    <StepUpDialog
      v-model:open="stepUp.open"
      :summary="stepUp.summary"
      :action="stepUp.action"
      :confirm-label="stepUp.confirmLabel"
    />
  </div>
</template>
