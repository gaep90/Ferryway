<script setup lang="ts">
import { CircleCheck, CircleMinus, Link, TriangleAlert } from "@lucide/vue";
import { onMounted, ref } from "vue";
import { useI18n } from "vue-i18n";
import { portainerApi } from "@/api/endpoints";
import type { PortainerEnvironment, PortainerInstance } from "@/api/types";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiBadge from "@/components/ui/UiBadge.vue";
import { errorKey } from "@/lib/errors";
import { environmentSupported, environmentUp } from "@/lib/stacks";

/** Environments of one Portainer instance with their type and the node they are linked to. */
const props = defineProps<{ instance: PortainerInstance }>();
const { t } = useI18n();

const environments = ref<PortainerEnvironment[]>([]);
const loaded = ref(false);
const error = ref("");

onMounted(async () => {
  try {
    environments.value = [...(await portainerApi.environments(props.instance.id))].sort((a, b) => a.name.localeCompare(b.name));
    loaded.value = true;
  } catch (err) {
    error.value = t(errorKey(err, "portainer"));
  }
});

const TYPES: Record<number, () => string> = {
  1: () => t("portainer.environments.types.1"),
  2: () => t("portainer.environments.types.2"),
  3: () => t("portainer.environments.types.3"),
  4: () => t("portainer.environments.types.4"),
  5: () => t("portainer.environments.types.5"),
  6: () => t("portainer.environments.types.6"),
  7: () => t("portainer.environments.types.7"),
};

function typeName(type: number): string {
  return TYPES[type]?.() ?? t("portainer.environments.types.other", { type });
}
</script>

<template>
  <div class="space-y-2" :data-testid="`environments-${instance.name}`">
    <h4 class="text-sm font-semibold">{{ t("portainer.environments.title", { name: instance.name }) }}</h4>
    <UiAlert v-if="error" variant="error">{{ error }}</UiAlert>
    <p v-else-if="!loaded" role="status" class="text-sm text-zinc-600 dark:text-zinc-400">{{ t("common.loading") }}</p>
    <p v-else-if="environments.length === 0" class="text-sm text-zinc-600 dark:text-zinc-400">{{ t("portainer.environments.empty") }}</p>
    <div v-else class="overflow-x-auto">
      <table class="w-full min-w-[36rem] text-left text-sm">
        <thead class="text-xs text-zinc-600 uppercase dark:text-zinc-400">
          <tr>
            <th scope="col" class="py-1.5 pr-3 font-medium">{{ t("portainer.environments.columns.name") }}</th>
            <th scope="col" class="py-1.5 pr-3 font-medium">{{ t("portainer.environments.columns.type") }}</th>
            <th scope="col" class="py-1.5 pr-3 font-medium">{{ t("portainer.environments.columns.status") }}</th>
            <th scope="col" class="py-1.5 font-medium">{{ t("portainer.environments.columns.node") }}</th>
          </tr>
        </thead>
        <tbody class="divide-y divide-zinc-200 dark:divide-zinc-800">
          <tr
            v-for="e in environments"
            :key="e.id"
            :class="['align-top', environmentSupported(e) ? '' : 'text-zinc-500 dark:text-zinc-500']"
            :data-testid="`environment-${e.name}`"
            :data-supported="environmentSupported(e)"
          >
            <th scope="row" class="py-2 pr-3 font-medium">{{ e.name }}</th>
            <td class="py-2 pr-3">
              {{ typeName(e.type) }}
              <UiBadge v-if="!environmentSupported(e)" class="ml-1" data-testid="environment-unsupported">
                {{ t("portainer.environments.unsupported") }}
              </UiBadge>
            </td>
            <td class="py-2 pr-3">
              <template v-if="environmentSupported(e)">
                <UiBadge v-if="environmentUp(e)" tone="success" :icon="CircleCheck">{{ t("portainer.environments.up") }}</UiBadge>
                <UiBadge v-else :icon="CircleMinus">{{ t("portainer.environments.down") }}</UiBadge>
              </template>
            </td>
            <td class="py-2">
              <template v-if="environmentSupported(e)">
                <div v-if="e.match === 'duplicate_engine_id'" data-testid="environment-duplicate">
                  <UiBadge tone="warning" :icon="TriangleAlert">{{ t("portainer.environments.duplicate") }}</UiBadge>
                  <p class="mt-1 max-w-64 text-xs text-zinc-600 dark:text-zinc-400">{{ t("portainer.environments.duplicateHint") }}</p>
                </div>
                <span v-else-if="e.node_id" class="inline-flex items-center gap-1" data-testid="environment-node">
                  <Link class="size-3.5" aria-hidden="true" />
                  {{ t("portainer.environments.linked", { node: e.node_name || e.node_id }) }}
                </span>
                <span v-else class="text-zinc-500">{{ t("portainer.environments.noNode") }}</span>
              </template>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
  </div>
</template>
