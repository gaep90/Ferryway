<script setup lang="ts">
// Node page details from GET /nodes/{id} (stage 4 design, "Web UI", node page): volumes and
// networks of Compose projects without a container, Ferryway containers left out of the
// inventory and the inventory warnings. Loaded when the section is opened.
import { ref } from "vue";
import { useI18n } from "vue-i18n";
import { nodesApi } from "@/api/endpoints";
import type { NodeDetail } from "@/api/types";
import { errorKey } from "@/lib/errors";
import { nodeWarnings } from "@/lib/nodes";
import UiAlert from "../ui/UiAlert.vue";
import UiButton from "../ui/UiButton.vue";
import UiInput from "../ui/UiInput.vue";

const props = defineProps<{ nodeId: string; admin?: boolean }>();
const { t } = useI18n();

const detail = ref<NodeDetail | null>(null);
const loading = ref(false);
const error = ref("");

async function load() {
  loading.value = true;
  error.value = "";
  try {
    detail.value = await nodesApi.get(props.nodeId);
    limit.value = detail.value.upload_limit_mbit ? String(detail.value.upload_limit_mbit) : "";
  } catch (err) {
    error.value = t(errorKey(err));
  } finally {
    loading.value = false;
  }
}

const limit = ref("");
const saving = ref(false);
const limitSaved = ref(false);
async function saveLimit() {
  saving.value = true;
  limitSaved.value = false;
  error.value = "";
  try {
    await nodesApi.uploadLimit(props.nodeId, limit.value === "" ? null : Number(limit.value));
    limitSaved.value = true;
  } catch (err) {
    error.value = t(errorKey(err));
  } finally {
    saving.value = false;
  }
}

function onToggle(event: Event) {
  if ((event.target as HTMLDetailsElement).open) void load();
}
</script>

<template>
  <details class="mt-1 text-xs font-normal" data-testid="node-details" @toggle="onToggle">
    <summary class="cursor-pointer text-muted-foreground underline-offset-2 hover:underline">
      {{ t("nodes.details.toggle") }}
    </summary>
    <div class="mt-2 max-w-72 space-y-2">
      <p v-if="loading && !detail" class="text-muted-foreground">{{ t("nodes.details.loading") }}</p>
      <UiAlert v-if="error" variant="error">{{ error }}</UiAlert>
      <template v-if="detail">
        <form v-if="admin" class="space-y-2" novalidate @submit.prevent="saveLimit">
          <UiInput v-model="limit" type="number" min="1" :label="t('nodes.uploadLimit.label')" :hint="t('nodes.uploadLimit.hint')" data-testid="upload-limit" />
          <div class="flex items-center gap-2">
            <UiButton type="submit" size="sm" variant="secondary" :loading="saving" data-testid="upload-limit-save">{{ t("common.save") }}</UiButton>
            <span v-if="limitSaved" role="status">{{ t("nodes.uploadLimit.saved") }}</span>
          </div>
        </form>
        <p data-testid="node-excluded">
          {{ t("nodes.details.excluded", { n: detail.excluded_ferryway_containers }) }}
        </p>
        <div>
          <p class="font-medium">{{ t("nodes.details.unattachedVolumes") }}</p>
          <ul v-if="detail.unattached_volumes.length" class="font-mono break-all" data-testid="unattached-volumes">
            <li v-for="v in detail.unattached_volumes" :key="v">{{ v }}</li>
          </ul>
          <p v-else class="text-muted-foreground">{{ t("nodes.details.none") }}</p>
        </div>
        <div>
          <p class="font-medium">{{ t("nodes.details.unattachedNetworks") }}</p>
          <ul v-if="detail.unattached_networks.length" class="font-mono break-all" data-testid="unattached-networks">
            <li v-for="n in detail.unattached_networks" :key="n">{{ n }}</li>
          </ul>
          <p v-else class="text-muted-foreground">{{ t("nodes.details.none") }}</p>
        </div>
        <p class="text-muted-foreground">{{ t("nodes.details.unattachedHint") }}</p>
        <ul v-if="detail.inventory_warnings.length" class="space-y-1" data-testid="inventory-warnings">
          <li v-for="w in nodeWarnings(detail.inventory_warnings)" :key="`${w.code}:${w.detail}`">
            <UiAlert variant="warning" :data-warning="w.code">
              {{ t(`nodes.details.warnings.${w.known ? w.code : "other"}`, { code: w.code }) }}
              <span v-if="w.detail" class="mt-1 block font-mono break-all">{{ w.detail }}</span>
            </UiAlert>
          </li>
        </ul>
      </template>
    </div>
  </details>
</template>
