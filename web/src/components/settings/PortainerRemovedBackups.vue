<script setup lang="ts">
import { ChevronDown, ChevronRight } from "@lucide/vue";
import { onMounted, reactive, ref, watch } from "vue";
import { useI18n } from "vue-i18n";
import { portainerApi } from "@/api/endpoints";
import type { PortainerRemovedBackups } from "@/api/types";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiButton from "@/components/ui/UiButton.vue";
import { errorKey } from "@/lib/errors";
import PortainerBackupCopies from "./PortainerBackupCopies.vue";

/** Copies of the configuration of instances no longer in Ferryway; nothing while there is none.
 * `instances`: how many are left, to read again after one is removed. */
const props = defineProps<{ admin: boolean; instances: number }>();
const { t } = useI18n();

const removed = ref<PortainerRemovedBackups[]>([]);
const loadError = ref("");
const opened = reactive<Record<string, boolean>>({});

async function load() {
  try {
    removed.value = await portainerApi.removedBackups();
    loadError.value = "";
  } catch (err) {
    loadError.value = t(errorKey(err, "portainerBackup"));
  }
}
onMounted(load);
watch(() => props.instances, load);
</script>

<template>
  <UiAlert v-if="loadError" variant="error" data-testid="removed-error">{{ loadError }}</UiAlert>
  <section v-else-if="removed.length" class="space-y-3 border-t border-border pt-4 text-sm" aria-labelledby="removed-title" data-testid="removed-backups">
    <div class="space-y-1">
      <h3 id="removed-title" class="font-semibold">{{ t("portainer.backup.removed.title") }}</h3>
      <p class="text-muted-foreground">{{ t("portainer.backup.removed.intro") }}</p>
    </div>
    <div v-for="r in removed" :key="r.instance_id" class="space-y-2" :data-testid="`removed-${r.instance_name}`">
      <p class="flex flex-wrap items-center gap-x-3 gap-y-1.5">
        <span class="min-w-0 font-medium break-all">{{ r.instance_name }}</span>
        <UiButton
          variant="secondary"
          size="sm"
          :aria-expanded="Boolean(opened[r.instance_id])"
          :aria-label="t('portainer.backup.removed.copiesOf', { n: r.copies.length, name: r.instance_name })"
          :data-testid="`removed-toggle-${r.instance_name}`"
          @click="opened[r.instance_id] = !opened[r.instance_id]"
        >
          <component :is="opened[r.instance_id] ? ChevronDown : ChevronRight" class="size-4" aria-hidden="true" />
          {{ t("portainer.backup.copies", { n: r.copies.length }) }}
        </UiButton>
      </p>
      <PortainerBackupCopies v-if="opened[r.instance_id]" :instance="{ id: r.instance_id, name: r.instance_name }" :copies="r.copies" :admin="admin" removed />
    </div>
  </section>
</template>
