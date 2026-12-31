<script setup lang="ts">
import { CircleArrowUp } from "@lucide/vue";
import { onMounted, ref } from "vue";
import { useI18n } from "vue-i18n";
import { nodesApi } from "@/api/endpoints";
import type { NodeSettings } from "@/api/types";
import StepUpDialog from "@/components/StepUpDialog.vue";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiSwitch from "@/components/ui/UiSwitch.vue";
import { errorKey } from "@/lib/errors";

/** Settings → Agent updates (phase 3). Observers read; admins change. */
defineProps<{ admin: boolean }>();
const { t } = useI18n();

const state = ref<NodeSettings | null>(null);
const error = ref("");
const message = ref("");
const asking = ref(false);
const wanted = ref(true);

onMounted(async () => {
  try {
    state.value = await nodesApi.settings();
  } catch (err) {
    error.value = t(errorKey(err));
  }
});

function ask(on: boolean) {
  message.value = "";
  wanted.value = on;
  asking.value = true;
}

async function save(code: string) {
  state.value = await nodesApi.saveSettings({ agent_auto_update: wanted.value }, code);
}
</script>

<template>
  <section
    class="space-y-4 rounded-xl border border-border bg-card p-5"
    aria-labelledby="agent-update-settings-title"
    data-testid="agent-update-settings"
  >
    <div>
      <h2 id="agent-update-settings-title" class="flex items-center gap-2 text-lg font-semibold">
        <CircleArrowUp class="size-5 text-muted-foreground" aria-hidden="true" />
        {{ t("nodes.update.settings.title") }}
      </h2>
      <p class="mt-1 text-sm text-muted-foreground">{{ t("nodes.update.settings.intro") }}</p>
    </div>
    <UiAlert v-if="error" variant="error">{{ error }}</UiAlert>
    <UiAlert v-if="message" variant="success" data-testid="agent-update-saved">{{ message }}</UiAlert>
    <template v-if="state">
      <div class="flex items-center gap-3 text-sm font-medium">
        <span>{{ t("nodes.update.settings.enabled") }}</span>
        <UiSwitch
          v-if="admin"
          :checked="state.agent_auto_update"
          :label="t('nodes.update.settings.enabled')"
          :on-text="t('nodes.update.settings.on')"
          :off-text="t('nodes.update.settings.off')"
          data-testid="agent-update-enabled"
          @change="ask($event)"
        />
        <span v-else data-testid="agent-update-readonly">{{
          t(state.agent_auto_update ? "nodes.update.settings.on" : "nodes.update.settings.off")
        }}</span>
      </div>
      <p class="text-sm break-words text-muted-foreground">{{ t("nodes.update.settings.image", { image: state.agent_image }) }}</p>
    </template>
    <StepUpDialog
      v-model:open="asking"
      mode="run"
      :summary="t(wanted ? 'nodes.update.settings.summaryOn' : 'nodes.update.settings.summaryOff')"
      :action="save"
      :confirm-label="t('nodes.update.settings.confirm')"
      @done="message = t('nodes.update.settings.saved')"
    />
  </section>
</template>
