<script setup lang="ts">
import { ref, watch } from "vue";
import { useI18n } from "vue-i18n";
import { useRoute } from "vue-router";
import { recoveryApi } from "@/api/endpoints";
import type { RecoveryHold } from "@/api/types";
import { useLocale } from "@/i18n";
import { formatDateTime } from "@/lib/format";
import { usePolling } from "@/lib/polling";
import { useAuthStore } from "@/stores/auth";
import StepUpDialog from "./StepUpDialog.vue";
import UiAlert from "./ui/UiAlert.vue";
import UiButton from "./ui/UiButton.vue";

// Stage 11, owner decision of 11 Dec: a central rebuilt from a catalog copy keeps rounds,
// backups and clean-up suspended until an administrator confirms that the old central is off.
// Shown on every page to administrators, who confirm it here with a fresh code.

/** How often the notice checks the hold. */
const HOLD_POLL_MS = 60_000;

const { t } = useI18n();
const { locale } = useLocale();
const auth = useAuthStore();
const route = useRoute();

const hold = ref<RecoveryHold | null>(null);
const confirming = ref(false);
const done = ref(false);

async function load(background: boolean) {
  if (!auth.isAdmin) {
    hold.value = null;
    return;
  }
  try {
    hold.value = await recoveryApi.hold({ background });
  } catch {
    // The notice keeps its last state; the next refresh tries again.
  }
}

const { refresh } = usePolling(({ background }) => load(background), HOLD_POLL_MS);
// Signed in (or the role changed) after the shell was mounted.
watch(
  () => auth.isAdmin,
  () => void refresh(),
);

async function confirm(code: string) {
  hold.value = await recoveryApi.confirmHold(code);
  done.value = true;
}

// The confirmation notice stays until the next page.
watch(
  () => route.fullPath,
  () => (done.value = false),
);

const date = (value: string | null) => formatDateTime(value, locale.value);
</script>

<template>
  <div v-if="hold?.held" class="mb-6" data-testid="recovery-hold">
    <UiAlert variant="warning" :title="t('recovery.hold.title')">
      <p>{{ t("recovery.hold.text", { since: date(hold.since), catalog: date(hold.catalog_created_at) }) }}</p>
      <div class="mt-3">
        <UiButton variant="secondary" data-testid="recovery-hold-confirm" @click="confirming = true">
          {{ t("recovery.hold.confirm") }}
        </UiButton>
      </div>
    </UiAlert>
  </div>
  <div v-else-if="done" class="mb-6" data-testid="recovery-hold-done">
    <UiAlert variant="success">{{ t("recovery.hold.done") }}</UiAlert>
  </div>
  <StepUpDialog
    v-model:open="confirming"
    :summary="t('recovery.hold.summary')"
    :confirm-label="t('recovery.hold.confirm')"
    :action="confirm"
  />
</template>
