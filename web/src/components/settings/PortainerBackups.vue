<script setup lang="ts">
import { ChevronDown, ChevronRight, CircleCheck, CircleHelp, CircleMinus, CircleX, LoaderCircle, Play, RotateCcw, Settings2 } from "@lucide/vue";
import { computed, ref, watch } from "vue";
import { useI18n } from "vue-i18n";
import { portainerApi } from "@/api/endpoints";
import type { PortainerBackupCopy, PortainerBackups, PortainerInstance } from "@/api/types";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiBadge from "@/components/ui/UiBadge.vue";
import UiButton from "@/components/ui/UiButton.vue";
import { useLocale } from "@/i18n";
import { BACKUP_POLL_MS } from "@/lib/activity";
import { errorKey } from "@/lib/errors";
import { formatBytes, formatDateTime } from "@/lib/format";
import { type PollRun, usePolling } from "@/lib/polling";
import { backupFailure } from "@/lib/portainerBackups";
import { daysText, formatInZone } from "@/lib/schedules";
import PortainerBackupForm from "./PortainerBackupForm.vue";
import PortainerRestoreGuide from "./PortainerRestoreGuide.vue";

/** Backup of one Portainer instance's configuration: state per destination, next run and copies
 * for everyone; settings, "back up now" and the restore for administrators. */
const props = defineProps<{ instance: PortainerInstance; admin: boolean; /** Installation time zone; empty while unknown. */ zone: string }>();
const { t } = useI18n();
const { locale } = useLocale();

const data = ref<PortainerBackups | null>(null);
const loadError = ref("");

async function load(run: PollRun) {
  try {
    data.value = await portainerApi.backups(props.instance.id, { background: run.background });
    loadError.value = "";
  } catch (err) {
    loadError.value = t(errorKey(err, "portainerBackup"));
  }
}
const { refresh } = usePolling(load, BACKUP_POLL_MS);

const when = (iso: string) => formatDateTime(iso, locale.value);
const copies = computed(() => [...(data.value?.copies ?? [])].sort((a, b) => b.created_at.localeCompare(a.created_at)));
const scheduleText = computed(() => {
  const s = data.value?.settings;
  if (!s?.enabled) return t("portainer.backup.off");
  return [s.at, daysText(t, s.weekdays, locale.value), props.zone].filter(Boolean).join(", ");
});
const nextText = computed(() => {
  const next = data.value?.next_run_at;
  if (!next) return t("portainer.backup.notPlanned");
  return props.zone ? t("schedules.nextIn", { at: formatInZone(next, props.zone, locale.value), zone: props.zone }) : when(next);
});
const failureText = (code: string) => {
  const { key, params } = backupFailure(code);
  return t(key, params);
};

// Back up now
const starting = ref(false);
const operation = ref("");
const actionError = ref("");
const saved = ref(false);

async function backupNow() {
  starting.value = true;
  operation.value = "";
  actionError.value = "";
  saved.value = false;
  try {
    operation.value = (await portainerApi.backupNow(props.instance.id)).operation_id;
  } catch (err) {
    actionError.value = t(errorKey(err, "portainerBackup"));
  } finally {
    starting.value = false;
  }
  await refresh();
}
// The run ended: the state below tells how, "started" would be out of date.
watch(
  () => data.value?.running,
  (now, before) => {
    if (before && !now) operation.value = "";
  },
);

const formOpen = ref(false);
function openForm() {
  operation.value = "";
  actionError.value = "";
  saved.value = false;
  formOpen.value = true;
}
function onSaved() {
  saved.value = true;
  void refresh();
}

const copiesOpen = ref(false);
const restoring = ref<PortainerBackupCopy | null>(null);
const guideOpen = ref(false);
function openGuide(copy: PortainerBackupCopy) {
  restoring.value = copy;
  guideOpen.value = true;
}
</script>

<template>
  <section class="space-y-3 rounded-lg border border-border p-4 text-sm" :aria-labelledby="`backup-title-${instance.id}`" :data-testid="`backup-${instance.name}`">
    <div class="space-y-1">
      <h3 :id="`backup-title-${instance.id}`" class="font-semibold">{{ t("portainer.backup.title") }}</h3>
      <p class="text-muted-foreground">{{ t("portainer.backup.intro") }}</p>
    </div>

    <UiAlert v-if="loadError" variant="error" data-testid="backup-load-error">{{ loadError }}</UiAlert>
    <p v-else-if="!data" role="status" class="text-muted-foreground">{{ t("common.loading") }}</p>

    <template v-if="data">
      <dl class="grid gap-x-4 gap-y-1 sm:grid-cols-[auto_1fr]">
        <dt class="text-muted-foreground">{{ t("portainer.backup.schedule") }}</dt>
        <dd data-testid="backup-schedule">{{ scheduleText }}</dd>
        <template v-if="data.settings.enabled">
          <dt class="text-muted-foreground">{{ t("portainer.backup.nextRun") }}</dt>
          <dd data-testid="backup-next">{{ nextText }}</dd>
        </template>
      </dl>

      <UiAlert v-if="!data.targets.length" variant="warning" data-testid="backup-no-targets">{{ t("portainer.backup.noTargets") }}</UiAlert>
      <ul v-else class="divide-y divide-border border-y border-border" :aria-label="t('portainer.backup.targets', { name: instance.name })">
        <li v-for="target in data.targets" :key="target.destination_id" class="space-y-1 py-2" :data-testid="`backup-target-${target.name}`">
          <div class="flex flex-wrap items-center gap-x-3 gap-y-1">
            <span class="min-w-0 font-medium break-all">{{ target.name }}</span>
            <UiBadge v-if="target.failure_code" tone="danger" :icon="CircleX">{{ t("portainer.backup.failed") }}</UiBadge>
            <UiBadge v-else-if="target.last_success_at" tone="success" :icon="CircleCheck">{{ t("portainer.backup.ok") }}</UiBadge>
            <UiBadge v-else :icon="CircleMinus">{{ t("portainer.backup.none") }}</UiBadge>
            <span v-if="target.last_success_at" class="text-xs text-muted-foreground">
              {{ t("portainer.backup.lastCopy", { time: when(target.last_success_at) }) }}
            </span>
          </div>
          <p v-if="target.failure_code" data-testid="backup-failure">{{ failureText(target.failure_code) }}</p>
        </li>
      </ul>

      <p v-if="data.running" role="status" class="flex items-center gap-1.5" data-testid="backup-running">
        <LoaderCircle class="size-4 animate-spin motion-reduce:animate-none" aria-hidden="true" />
        {{ t("portainer.backup.running") }}
      </p>
      <UiAlert v-if="operation" variant="info" data-testid="backup-started">
        {{ t("portainer.backup.started") }}
        <RouterLink :to="{ name: 'operation', params: { id: operation } }" class="font-medium underline underline-offset-2 hover:no-underline">
          {{ t("portainer.backup.openOperation") }}
        </RouterLink>
      </UiAlert>
      <UiAlert v-if="actionError" variant="error" data-testid="backup-error">{{ actionError }}</UiAlert>
      <UiAlert v-if="saved" variant="success" data-testid="backup-saved">{{ t("portainer.backup.form.saved") }}</UiAlert>

      <div class="flex flex-wrap gap-1.5">
        <template v-if="admin">
          <UiButton variant="secondary" size="sm" :loading="starting" data-testid="backup-now" @click="backupNow">
            <Play v-if="!starting" class="size-4" aria-hidden="true" />
            {{ t("portainer.backup.now") }}
          </UiButton>
          <UiButton variant="secondary" size="sm" data-testid="backup-settings" @click="openForm">
            <Settings2 class="size-4" aria-hidden="true" />
            {{ t("portainer.backup.form.open") }}
          </UiButton>
        </template>
        <UiButton v-if="copies.length" variant="secondary" size="sm" :aria-expanded="copiesOpen" data-testid="backup-copies-toggle" @click="copiesOpen = !copiesOpen">
          <component :is="copiesOpen ? ChevronDown : ChevronRight" class="size-4" aria-hidden="true" />
          {{ t("portainer.backup.copies", { n: copies.length }) }}
        </UiButton>
      </div>
      <p v-if="!copies.length" class="text-muted-foreground" data-testid="backup-no-copies">{{ t("portainer.backup.noCopies") }}</p>

      <ul v-else-if="copiesOpen" class="divide-y divide-border border-t border-border" data-testid="backup-copies">
        <li v-for="copy in copies" :key="copy.run_id" class="flex flex-wrap items-start justify-between gap-2 py-2.5" :data-testid="`copy-${copy.run_id}`">
          <div class="min-w-0 flex-1 basis-52 space-y-1">
            <p class="flex flex-wrap items-center gap-2 font-medium">
              {{ when(copy.created_at) }}
              <UiBadge v-if="copy.status === 'unchecked'" tone="warning" :icon="CircleHelp" data-testid="copy-unchecked">{{ t("portainer.backup.unchecked") }}</UiBadge>
            </p>
            <p class="flex flex-wrap gap-x-3 text-xs text-muted-foreground">
              <span v-if="copy.portainer_version">{{ t("portainer.backup.version", { version: copy.portainer_version }) }}</span>
              <span>{{ formatBytes(copy.size_bytes, locale) }}</span>
              <span class="min-w-0 break-words">{{ t("portainer.backup.on", { destinations: copy.destinations.map((d) => d.name).join(", ") }) }}</span>
            </p>
            <p v-if="copy.status === 'unchecked'" class="text-xs text-muted-foreground">{{ t("portainer.backup.uncheckedHint") }}</p>
            <p v-if="copy.moved_since.length" class="break-words text-warning-ink" data-testid="copy-moved">
              {{ t("portainer.backup.movedSince", { stacks: copy.moved_since.join(", ") }) }}
            </p>
          </div>
          <UiButton
            v-if="admin"
            variant="secondary"
            size="sm"
            :aria-label="t('portainer.backup.restoreCopy', { time: when(copy.created_at) })"
            :data-testid="`restore-${copy.run_id}`"
            @click="openGuide(copy)"
          >
            <RotateCcw class="size-4" aria-hidden="true" />
            {{ t("portainer.backup.restore") }}
          </UiButton>
        </li>
      </ul>

      <template v-if="admin">
        <PortainerBackupForm v-model:open="formOpen" :instance="instance" :settings="data.settings" :zone="zone" @saved="onSaved" />
        <PortainerRestoreGuide v-if="restoring" v-model:open="guideOpen" :instance="instance" :copy="restoring" />
      </template>
    </template>
  </section>
</template>
