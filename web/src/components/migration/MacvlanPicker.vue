<script setup lang="ts">
// For each macvlan network whose parent interface is missing on the arrival node: a native
// select of the candidate interfaces, with no preselection even with one candidate (owner
// question 40). Choosing saves the choice on the plan; the central checks again.
import { useI18n } from "vue-i18n";
import type { MacvlanItem } from "@/lib/migrations";

defineProps<{ items: MacvlanItem[]; to: string; choices: Record<string, string>; disabled?: boolean }>();
const emit = defineEmits<{ choose: [network: string, iface: string] }>();
const { t } = useI18n();
const fieldId = (network: string) => `macvlan-${network.replace(/[^a-zA-Z0-9_-]/g, "_")}`;
</script>

<template>
  <div class="space-y-2" data-testid="macvlan-picker">
    <div v-for="item in items" :key="item.network" class="space-y-1">
      <label :for="fieldId(item.network)" class="block text-sm font-medium">
        {{ t("migration.macvlanLabel", { to, network: item.network, parent: item.parent }) }}
      </label>
      <select
        :id="fieldId(item.network)"
        class="min-h-11 w-full max-w-xs rounded-lg border border-input bg-card px-3 text-sm sm:min-h-9"
        :value="choices[item.network] ?? ''"
        :disabled="disabled"
        :data-testid="`macvlan-select-${item.network}`"
        @change="emit('choose', item.network, ($event.target as HTMLSelectElement).value)"
      >
        <option value="" disabled>{{ t("migration.macvlanPlaceholder") }}</option>
        <option v-for="c in item.candidates" :key="c" :value="c">{{ c }}</option>
      </select>
      <p v-if="choices[item.network]" class="text-xs text-muted-foreground">{{ t("migration.macvlanChosen", { iface: choices[item.network] }) }}</p>
    </div>
  </div>
</template>
