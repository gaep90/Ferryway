<script setup lang="ts">
import { ShieldCheck } from "@lucide/vue";
import { computed, onMounted, ref } from "vue";
import { useI18n } from "vue-i18n";
import { nodesApi } from "@/api/endpoints";
import type { NodeInfo } from "@/api/types";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiButton from "@/components/ui/UiButton.vue";
import UiInput from "@/components/ui/UiInput.vue";
import UiSelect from "@/components/ui/UiSelect.vue";
import UiSwitch from "@/components/ui/UiSwitch.vue";
import { formatDateTime } from "@/lib/format";
import { parseInterval, restoreTestErrorKey, restoreTestsApi, type RestoreTestState } from "@/lib/restoreTests";

/** Settings → Restore test (phase 3). Observers read; admins change. */
defineProps<{ admin: boolean }>();
const { t, locale } = useI18n();

const state = ref<RestoreTestState | null>(null);
const nodes = ref<NodeInfo[]>([]);
const enabled = ref(true);
const interval = ref("30");
const node = ref("");
const loadError = ref("");
const error = ref("");
const message = ref("");
const busy = ref(false);

function show(found: RestoreTestState) {
  state.value = found;
  enabled.value = found.enabled;
  interval.value = String(found.interval_days);
  node.value = found.node_id ?? "";
}

onMounted(async () => {
  try {
    const [found, list] = await Promise.all([restoreTestsApi.settings(), nodesApi.list()]);
    nodes.value = list;
    show(found);
  } catch (err) {
    loadError.value = t(restoreTestErrorKey(err));
  }
});

const days = computed(() => parseInterval(interval.value));
const nodeOptions = computed(() => [
  { value: "", label: t("restoreTest.settings.nodeStack") },
  ...nodes.value.filter((n) => n.status === "active" || n.id === node.value).map((n) => ({ value: n.id, label: n.name })),
]);
const summary = computed(() => {
  const found = state.value;
  if (!found) return "";
  const name = nodes.value.find((n) => n.id === found.node_id)?.name ?? found.node_id;
  return name
    ? t("restoreTest.settings.summaryNode", { days: found.interval_days, node: name })
    : t("restoreTest.settings.summary", { days: found.interval_days });
});

async function save() {
  message.value = "";
  error.value = "";
  if (days.value === null) return;
  busy.value = true;
  try {
    show(await restoreTestsApi.save({ enabled: enabled.value, interval_days: days.value, node_id: node.value || null }));
    message.value = t("restoreTest.settings.saved");
  } catch (err) {
    error.value = t(restoreTestErrorKey(err));
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <section
    class="space-y-4 rounded-xl border border-border bg-card p-5"
    aria-labelledby="restore-test-settings-title"
    data-testid="restore-test-settings"
  >
    <div>
      <h2 id="restore-test-settings-title" class="flex items-center gap-2 text-lg font-semibold">
        <ShieldCheck class="size-5 text-muted-foreground" aria-hidden="true" />
        {{ t("restoreTest.settings.title") }}
      </h2>
      <p class="mt-1 text-sm text-muted-foreground">{{ t("restoreTest.settings.intro") }}</p>
    </div>
    <UiAlert v-if="loadError" variant="error">{{ loadError }}</UiAlert>
    <UiAlert v-if="message" variant="success" data-testid="restore-test-saved">{{ message }}</UiAlert>
    <UiAlert v-if="error" variant="error" data-testid="restore-test-settings-error">{{ error }}</UiAlert>

    <template v-if="state">
      <form v-if="admin" class="space-y-4" novalidate @submit.prevent="save">
        <div class="flex items-center gap-3 text-sm font-medium">
          <span>{{ t("restoreTest.settings.enabled") }}</span>
          <UiSwitch
            :checked="enabled"
            :label="t('restoreTest.settings.enabled')"
            :on-text="t('restoreTest.settings.on')"
            :off-text="t('restoreTest.settings.off')"
            data-testid="restore-test-enabled"
            @change="enabled = $event"
          />
        </div>
        <div class="grid gap-3 sm:grid-cols-2">
          <UiInput
            v-model="interval"
            :label="t('restoreTest.settings.interval')"
            :hint="t('restoreTest.settings.intervalHint')"
            :error="days === null ? t('restoreTest.settings.intervalInvalid') : ''"
            inputmode="numeric"
            data-testid="restore-test-interval"
          />
          <UiSelect
            v-model="node"
            :label="t('restoreTest.settings.node')"
            :hint="t('restoreTest.settings.nodeHint')"
            :options="nodeOptions"
            data-testid="restore-test-node"
          />
        </div>
        <UiButton type="submit" :loading="busy" :disabled="days === null" data-testid="restore-test-save">
          {{ t("restoreTest.settings.save") }}
        </UiButton>
      </form>
      <p v-else-if="state.enabled" class="text-sm" data-testid="restore-test-readonly">{{ summary }}</p>
      <p class="text-sm text-muted-foreground" data-testid="restore-test-next">
        {{ state.next_at ? t("restoreTest.settings.next", { date: formatDateTime(state.next_at, locale) }) : t("restoreTest.settings.never") }}
      </p>
      <UiAlert v-if="state.blocked && state.blocked !== 'no_stack'" variant="warning" data-testid="restore-test-blocked">
        {{ t(`restoreTest.blocked.${state.blocked}`) }}
      </UiAlert>
    </template>
  </section>
</template>
