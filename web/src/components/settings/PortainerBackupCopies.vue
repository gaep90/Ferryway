<script setup lang="ts">
import { CircleHelp, RotateCcw } from "@lucide/vue";
import { computed, ref } from "vue";
import { useI18n } from "vue-i18n";
import type { PortainerBackupCopy, PortainerInstance } from "@/api/types";
import UiBadge from "@/components/ui/UiBadge.vue";
import UiButton from "@/components/ui/UiButton.vue";
import { useLocale } from "@/i18n";
import { formatBytes, formatDateTime } from "@/lib/format";
import PortainerRestoreGuide from "./PortainerRestoreGuide.vue";

/** The copies of one Portainer instance's configuration, newest first, with the guided restore for
 * administrators. `removed`: the instance is no longer in Ferryway. */
const props = defineProps<{ instance: Pick<PortainerInstance, "id" | "name">; copies: PortainerBackupCopy[]; admin: boolean; removed?: boolean }>();
const { t } = useI18n();
const { locale } = useLocale();

const when = (iso: string) => formatDateTime(iso, locale.value);
const newestFirst = computed(() => [...props.copies].sort((a, b) => b.created_at.localeCompare(a.created_at)));

const restoring = ref<PortainerBackupCopy | null>(null);
const guideOpen = ref(false);
function openGuide(copy: PortainerBackupCopy) {
  restoring.value = copy;
  guideOpen.value = true;
}
</script>

<template>
  <ul class="divide-y divide-border border-t border-border" data-testid="backup-copies">
    <li v-for="copy in newestFirst" :key="copy.run_id" class="flex flex-wrap items-start justify-between gap-2 py-2.5" :data-testid="`copy-${copy.run_id}`">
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
  <PortainerRestoreGuide v-if="admin && restoring" v-model:open="guideOpen" :instance="instance" :copy="restoring" :removed="removed" />
</template>
