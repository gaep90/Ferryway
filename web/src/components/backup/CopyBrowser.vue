<script setup lang="ts">
import { Download, File, FileQuestion, Folder, FolderOpen, Link2, X } from "@lucide/vue";
import { computed, nextTick, onMounted, ref } from "vue";
import { useI18n } from "vue-i18n";
import { ApiError, StepUpError } from "@/api/client";
import type { BackupCopy } from "@/api/types";
import StepUpDialog from "@/components/StepUpDialog.vue";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiButton from "@/components/ui/UiButton.vue";
import { useLocale } from "@/i18n";
import { browseApi, browseErrorKey, type BrowseFolder, type BrowseItem, crumbs } from "@/lib/browseCopy";
import { formatBytes, formatDateTime } from "@/lib/format";

/** The content of one copy: a step-up code opens it, then folders and downloads until the
 * ticket ends. Read by the central, so it works with the stack's node off. */
const props = defineProps<{ copy: BackupCopy }>();
const emit = defineEmits<{ close: [] }>();
const { t } = useI18n();
const { locale } = useLocale();

const asking = ref(true);
const ticket = ref("");
const items = ref<BrowseItem[]>([]);
const item = ref<BrowseItem | null>(null);
const folder = ref<BrowseFolder | null>(null);
const loading = ref(false);
const error = ref("");
const heading = ref<HTMLElement | null>(null);
const date = computed(() => formatDateTime(props.copy.snapshot_time ?? props.copy.created_at, locale.value));
const trail = computed(() => (item.value && folder.value ? crumbs(item.value, folder.value.path) : []));
const icons = { dir: Folder, file: File, symlink: Link2, other: FileQuestion } as const;
const downloadable = (kind: string) => kind === "dir" || kind === "file";
const link = (path: string) => browseApi.downloadUrl(props.copy.id, ticket.value, path);
onMounted(() => heading.value?.scrollIntoView?.({ block: "nearest" }));

function failed(err: unknown) {
  error.value = t(browseErrorKey(err));
  if (err instanceof ApiError && err.code === "browse_expired") {
    ticket.value = "";
    folder.value = null;
  }
}

async function open(code: string) {
  error.value = "";
  try {
    const out = await browseApi.open(props.copy.id, code);
    ticket.value = out.ticket;
    items.value = out.items;
    item.value = null;
    folder.value = null;
    const [only] = out.items;
    if (only && out.items.length === 1) await enter(only.path, only);
    await nextTick();
    heading.value?.focus();
  } catch (err) {
    if (err instanceof StepUpError) throw err; // shown in the dialog
    failed(err);
  }
}

async function enter(path: string, of: BrowseItem | null = item.value) {
  loading.value = true;
  error.value = "";
  try {
    folder.value = await browseApi.folder(props.copy.id, ticket.value, path);
    item.value = of;
  } catch (err) {
    failed(err);
  } finally {
    loading.value = false;
  }
}
function toItems() {
  item.value = null;
  folder.value = null;
}
</script>

<template>
  <section class="space-y-3 rounded-xl border border-border bg-card p-4" aria-labelledby="browse-title" data-testid="copy-browser">
    <div class="flex items-start justify-between gap-3">
      <h4 id="browse-title" ref="heading" tabindex="-1" class="flex items-center gap-2 font-semibold outline-none">
        <FolderOpen class="size-5 text-muted-foreground" aria-hidden="true" />
        {{ t("browse.title", { date }) }}
      </h4>
      <UiButton variant="secondary" size="sm" data-testid="browse-close" @click="emit('close')">
        <X class="size-4" aria-hidden="true" />
        {{ t("browse.close") }}
      </UiButton>
    </div>
    <UiAlert v-if="error" variant="error" data-testid="browse-error">{{ error }}</UiAlert>
    <div v-if="!ticket" class="space-y-2">
      <p class="text-sm text-muted-foreground">{{ t("browse.locked") }}</p>
      <UiButton size="sm" data-testid="browse-open" @click="asking = true">{{ t("browse.open") }}</UiButton>
    </div>
    <template v-else>
      <nav v-if="folder" :aria-label="t('browse.trail')" class="flex flex-wrap items-center gap-1 text-sm" data-testid="browse-trail">
        <template v-if="items.length > 1">
          <button type="button" class="text-primary hover:underline" data-testid="browse-items" @click="toItems">{{ t("browse.items") }}</button>
          <span aria-hidden="true">/</span>
        </template>
        <template v-for="(crumb, n) in trail" :key="crumb.path">
          <span v-if="n === trail.length - 1" aria-current="page" class="font-medium break-all">{{ crumb.name }}</span>
          <template v-else>
            <button type="button" class="text-primary break-all hover:underline" @click="enter(crumb.path)">{{ crumb.name }}</button>
            <span aria-hidden="true">/</span>
          </template>
        </template>
      </nav>
      <ul v-if="!folder" class="divide-y divide-border text-sm" data-testid="browse-item-list">
        <li v-for="i in items" :key="i.path" class="flex items-center gap-2 py-2">
          <Folder class="size-4 shrink-0 text-muted-foreground" aria-hidden="true" />
          <button type="button" class="text-left text-primary break-all hover:underline" @click="enter(i.path, i)">{{ i.name }}</button>
          <span class="text-muted-foreground">{{ i.kind === "bind" ? t("browse.bind") : t("browse.volume") }}</span>
        </li>
      </ul>
      <p v-else-if="folder.entries.length === 0" class="text-sm text-muted-foreground">{{ t("browse.empty") }}</p>
      <div v-else class="overflow-x-auto" :aria-busy="loading">
        <table class="w-full min-w-[32rem] text-left text-sm" data-testid="browse-table">
          <thead class="border-b border-border text-xs text-muted-foreground uppercase">
            <tr>
              <th scope="col" class="py-2 pr-4 font-medium">{{ t("browse.columns.name") }}</th>
              <th scope="col" class="px-4 py-2 font-medium">{{ t("browse.columns.size") }}</th>
              <th scope="col" class="px-4 py-2 font-medium">{{ t("browse.columns.modified") }}</th>
              <th scope="col" class="py-2 pl-4 font-medium"><span class="sr-only">{{ t("browse.download") }}</span></th>
            </tr>
          </thead>
          <tbody class="divide-y divide-border">
            <tr v-for="e in folder.entries" :key="e.path">
              <td class="py-2 pr-4">
                <span class="flex items-center gap-2">
                  <component :is="icons[e.kind] ?? FileQuestion" class="size-4 shrink-0 text-muted-foreground" aria-hidden="true" />
                  <button v-if="e.kind === 'dir'" type="button" class="text-left text-primary break-all hover:underline" @click="enter(e.path)">
                    {{ e.name }}
                  </button>
                  <span v-else class="break-all">{{ e.name }}</span>
                  <span v-if="!downloadable(e.kind)" class="text-xs text-muted-foreground">{{
                    e.kind === "symlink" ? t("browse.symlink") : t("browse.special")
                  }}</span>
                </span>
              </td>
              <td class="px-4 py-2 whitespace-nowrap">{{ e.size === null ? "–" : formatBytes(e.size, locale) }}</td>
              <td class="px-4 py-2 whitespace-nowrap">{{ e.modified ? formatDateTime(e.modified, locale) : "–" }}</td>
              <td class="py-2 pl-4 text-right whitespace-nowrap">
                <a
                  v-if="downloadable(e.kind)"
                  :href="link(e.path)"
                  download
                  class="inline-flex items-center gap-1 text-primary hover:underline"
                  :aria-label="t('browse.downloadLabel', { name: e.name })"
                  data-testid="browse-download"
                >
                  <Download class="size-4" aria-hidden="true" />
                  {{ e.kind === "dir" ? t("browse.downloadZip") : t("browse.download") }}
                </a>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <p v-if="folder?.truncated" class="text-sm text-muted-foreground" data-testid="browse-truncated">
        {{ t("browse.truncated", { n: folder.entries.length }) }}
      </p>
    </template>
    <StepUpDialog v-model:open="asking" :summary="t('browse.summary', { date })" :action="open" :confirm-label="t('browse.open')" />
  </section>
</template>
