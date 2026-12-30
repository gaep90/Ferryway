<script setup lang="ts">
import { ArrowLeft, CircleCheck, Eye, EyeOff, History, LogIn, Search } from "@lucide/vue";
import { computed, onBeforeUnmount, onMounted, ref } from "vue";
import { useI18n } from "vue-i18n";
import { ApiError } from "@/api/client";
import { recoveryApi } from "@/api/endpoints";
import type { RecoveryReport, RestoreCatalogInfo, RestoreDestination } from "@/api/types";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiButton from "@/components/ui/UiButton.vue";
import UiInput from "@/components/ui/UiInput.vue";
import UiSelect from "@/components/ui/UiSelect.vue";
import { formatDateTime, formatNumber } from "@/lib/format";
import { installationErrorKey } from "@/lib/recovery";

const props = defineProps<{ setupCode: string }>();
const emit = defineEmits<{ back: []; codeRejected: []; restored: []; signIn: [] }>();
const { t, locale } = useI18n();

// The master key stays in this component only and is wiped when it is left or the restore ends.
const masterKey = ref("");
const showKey = ref(false);
const FORM_KINDS = ["local", "nfs"];
const kinds = ref<string[]>(["local"]);
const kind = ref("local");
const path = ref("");
const host = ref("");
const hostError = ref("");
const uid = ref("");
const gid = ref("");
const root = ref("ferryway");
const busy = ref(false);
const error = ref("");
const keyError = ref("");
const pathError = ref("");
const found = ref<RestoreCatalogInfo | null>(null);
const report = ref<RecoveryReport | null>(null);

const kindOptions = computed(() =>
  kinds.value.map((k) => ({ value: k, label: k === "local" ? t("recovery.kindLocal") : t(`destinations.kinds.${k}`) })),
);

onMounted(async () => {
  try {
    const answer = await recoveryApi.kinds();
    // Only the kinds this form has fields for: SMB, SFTP, FTP and S3 need their own fields here first.
    const usable = answer.kinds.filter((k) => FORM_KINDS.includes(k));
    if (usable.length) kinds.value = usable;
  } catch {
    // Keep the built-in kind; the next call reports any connection problem.
  }
});
onBeforeUnmount(() => {
  masterKey.value = "";
});

function destination(): RestoreDestination {
  const folder = path.value.trim();
  const params: Record<string, string | number> = kind.value === "nfs" ? { host: host.value.trim(), export: folder } : { path: folder };
  if (kind.value === "nfs" && /^\d+$/.test(uid.value.trim())) params.uid = Number(uid.value);
  if (kind.value === "nfs" && /^\d+$/.test(gid.value.trim())) params.gid = Number(gid.value);
  return { kind: kind.value, params, root: root.value.trim() || "ferryway" };
}

function fail(err: unknown) {
  if (err instanceof ApiError && (err.status === 401 || err.status === 403)) {
    masterKey.value = "";
    emit("codeRejected");
    return;
  }
  error.value = t(installationErrorKey(err));
}

function check(): boolean {
  keyError.value = masterKey.value.replace(/[\s-]/g, "").length === 52 ? "" : t("recovery.keyLength");
  pathError.value = path.value.trim().startsWith("/") ? "" : t("recovery.pathAbsolute");
  hostError.value = kind.value === "nfs" && !host.value.trim() ? t("destinations.errors.required") : "";
  return !keyError.value && !pathError.value && !hostError.value;
}

async function inspect() {
  error.value = "";
  found.value = null;
  if (!check()) return;
  busy.value = true;
  try {
    found.value = await recoveryApi.inspect(props.setupCode, masterKey.value, destination());
  } catch (err) {
    fail(err);
  } finally {
    busy.value = false;
  }
}

async function apply() {
  if (!found.value) return;
  error.value = "";
  busy.value = true;
  try {
    const answer = await recoveryApi.apply(props.setupCode, masterKey.value, destination(), found.value.snapshot_id);
    masterKey.value = "";
    report.value = answer.report;
    emit("restored");
  } catch (err) {
    fail(err);
  } finally {
    busy.value = false;
  }
}

const date = (value: string | null | undefined) => formatDateTime(value, locale.value);
const count = (name: string) => formatNumber(found.value?.counts[name] ?? 0, locale.value);

function differenceText(kindName: string): string {
  const known = ["repository_missing", "repository_unreadable", "repository_unknown", "snapshot_missing", "snapshot_unknown", "destination_not_checked"];
  return known.includes(kindName) ? t(`recovery.difference.${kindName}`) : kindName;
}
</script>

<template>
  <div v-if="report" class="space-y-4" data-testid="restore-done">
    <p class="flex items-center gap-2 text-lg font-semibold">
      <CircleCheck class="size-6 text-success" aria-hidden="true" />
      {{ t("recovery.doneTitle") }}
    </p>
    <p class="text-sm text-foreground-soft">{{ t("recovery.doneText") }}</p>
    <p class="text-sm text-foreground-soft">{{ t("recovery.agents") }}</p>
    <UiAlert variant="warning" data-testid="restore-held">{{ t("recovery.held") }}</UiAlert>
    <section class="space-y-2" aria-labelledby="restore-report">
      <h3 id="restore-report" class="text-base font-semibold">{{ t("recovery.reportTitle") }}</h3>
      <UiAlert v-if="!report.catalog_checked" variant="info">{{ t("recovery.catalogNotChecked") }}</UiAlert>
      <ul class="list-disc space-y-1 pl-5 text-sm" data-testid="restore-destinations">
        <li v-for="d in report.destinations" :key="d.label">
          {{ d.checked ? t("recovery.destinationChecked", { name: d.label, found: d.repositories, readable: d.readable }) : t("recovery.destinationNotChecked", { name: d.label }) }}
        </li>
      </ul>
      <p v-if="!report.differences.length" class="text-sm" data-testid="restore-no-differences">{{ t("recovery.noDifferences") }}</p>
      <ul v-else class="space-y-1 text-sm" data-testid="restore-differences">
        <li v-for="(d, i) in report.differences" :key="i" class="rounded-md border border-warning-line bg-warning-soft px-3 py-2">
          {{ differenceText(d.kind) }}
          <span v-if="d.repository_id" class="font-mono text-xs"> · {{ d.repository_id }}</span>
          <span v-if="d.count" class="text-xs"> · {{ t("recovery.copies", { n: d.count }) }}</span>
        </li>
      </ul>
    </section>
    <UiButton data-testid="restore-sign-in" @click="emit('signIn')">
      <LogIn class="size-4" aria-hidden="true" />
      {{ t("recovery.toLogin") }}
    </UiButton>
  </div>

  <div v-else class="space-y-5">
    <p class="text-sm text-foreground-soft">{{ t("recovery.intro") }}</p>
    <form class="space-y-4" novalidate @submit.prevent="inspect">
      <div class="space-y-1">
        <UiInput
          v-model="masterKey"
          :type="showKey ? 'text' : 'password'"
          :label="t('recovery.key')"
          :hint="t('recovery.keyHint')"
          :error="keyError"
          mono
          autocomplete="off"
          autocapitalize="characters"
          spellcheck="false"
          data-testid="restore-key"
        />
        <button
          type="button"
          class="inline-flex items-center gap-1.5 text-sm text-primary underline-offset-2 hover:underline"
          :aria-pressed="showKey"
          data-testid="restore-key-toggle"
          @click="showKey = !showKey"
        >
          <component :is="showKey ? EyeOff : Eye" class="size-4" aria-hidden="true" />
          {{ showKey ? t("recovery.hideKey") : t("recovery.showKey") }}
        </button>
      </div>
      <UiSelect v-model="kind" :label="t('recovery.kind')" :options="kindOptions" data-testid="restore-kind" />
      <UiInput v-if="kind === 'nfs'" v-model="host" :label="t('destinations.form.host')" :error="hostError" spellcheck="false" data-testid="restore-host" />
      <UiInput
        v-model="path"
        :label="kind === 'nfs' ? t('destinations.form.export') : t('recovery.path')"
        :hint="kind === 'nfs' ? t('destinations.form.exportHint') : t('recovery.pathHint')"
        :error="pathError"
        autocomplete="off"
        spellcheck="false"
        :placeholder="kind === 'nfs' ? '/volume1/backup' : '/mnt/backup'"
        data-testid="restore-path"
      />
      <details v-if="kind === 'nfs'" class="text-sm">
        <summary class="cursor-pointer font-medium">{{ t("destinations.form.nfsAdvanced") }}</summary>
        <div class="mt-2 grid gap-3 sm:grid-cols-2">
          <UiInput v-model="uid" :label="t('destinations.form.uid')" inputmode="numeric" />
          <UiInput v-model="gid" :label="t('destinations.form.gid')" inputmode="numeric" />
        </div>
      </details>
      <UiInput v-model="root" :label="t('recovery.root')" :hint="t('recovery.rootHint')" autocomplete="off" spellcheck="false" data-testid="restore-root" />
      <UiAlert v-if="error" variant="error" data-testid="restore-error">{{ error }}</UiAlert>
      <div class="flex flex-wrap gap-2">
        <UiButton type="submit" :loading="busy && !found" data-testid="restore-find">
          <Search class="size-4" aria-hidden="true" />
          {{ t("recovery.find") }}
        </UiButton>
        <UiButton variant="secondary" type="button" @click="emit('back')">
          <ArrowLeft class="size-4" aria-hidden="true" />
          {{ t("recovery.back") }}
        </UiButton>
      </div>
    </form>

    <section
      v-if="found"
      class="space-y-3 rounded-lg border border-border p-4"
      aria-labelledby="restore-found"
      data-testid="restore-found"
    >
      <h3 id="restore-found" class="text-base font-semibold">{{ t("recovery.foundTitle") }}</h3>
      <dl class="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 text-sm">
        <dt class="text-muted-foreground">{{ t("recovery.foundDate") }}</dt>
        <dd>{{ date(found.created_at) }}</dd>
        <dt class="text-muted-foreground">{{ t("recovery.foundVersion") }}</dt>
        <dd>{{ found.ferryway_version }}</dd>
        <dt class="text-muted-foreground">{{ t("recovery.foundContent") }}</dt>
        <dd>{{ t("recovery.foundCounts", { users: count("users"), nodes: count("nodes"), stacks: count("stacks") }) }}</dd>
        <dt class="text-muted-foreground">{{ t("recovery.foundVersions") }}</dt>
        <dd>{{ formatNumber(found.versions, locale) }}</dd>
      </dl>
      <UiAlert v-if="!found.compatible" variant="error" data-testid="restore-incompatible">
        {{ t(found.reason === "catalog_too_new" ? "recovery.errors.tooNew" : "recovery.errors.invalid") }}
      </UiAlert>
      <template v-else>
        <UiAlert variant="warning">{{ t("recovery.replaceWarning") }}</UiAlert>
        <UiButton :loading="busy" data-testid="restore-apply" @click="apply">
          <History class="size-4" aria-hidden="true" />
          {{ t("recovery.apply") }}
        </UiButton>
      </template>
    </section>
  </div>
</template>
