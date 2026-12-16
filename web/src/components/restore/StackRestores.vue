<script setup lang="ts">
import { History, RotateCcw } from "@lucide/vue";
import { computed, ref, watch } from "vue";
import { useI18n } from "vue-i18n";
import { useRouter } from "vue-router";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiBadge from "@/components/ui/UiBadge.vue";
import UiButton from "@/components/ui/UiButton.vue";
import { errorKey } from "@/lib/errors";
import { formatDateTime } from "@/lib/format";
import { usePolling } from "@/lib/polling";
import { FINAL_STATES, restoresApi, type RestoreSummary, type StackClaim } from "@/lib/restores";

/** "Restores" section of the stack page (stage 10): the restore in progress, the last restores,
 * what a restore to another node left on the node the stack came from, and, for
 * administrators, the way into the wizard. */
const props = defineProps<{ stackId: string; admin: boolean }>();
const { t, locale } = useI18n();
const router = useRouter();

const RECENT = 5;
const restores = ref<RestoreSummary[] | null>(null);
const remnants = ref<StackClaim[]>([]);
const error = ref("");

async function load({ background }: { background: boolean }) {
  try {
    const [list, claims] = await Promise.all([
      restoresApi.list(props.stackId, { background }),
      restoresApi.claims(props.stackId, { background }),
    ]);
    restores.value = list;
    // A migration's claims are shown on the migration page, not here (phase 2).
    remnants.value = claims.claims.filter((c) => c.kind === "remnant" && !c.migration_id);
    error.value = "";
  } catch (err) {
    error.value = t(errorKey(err));
  }
}
const { refresh } = usePolling(load, 10_000);
watch(
  () => props.stackId,
  () => {
    restores.value = null;
    remnants.value = [];
    void refresh();
  },
);

const state = (r: RestoreSummary) => r.run_state ?? r.state;
/** A plan being checked, or a run that has not ended. */
const live = (r: RestoreSummary) =>
  r.state === "checking" || (r.state === "started" && !FINAL_STATES.includes(r.run_state ?? ""));
const current = computed(() => restores.value?.find(live) ?? null);
const recent = computed(() => (restores.value ?? []).slice(0, RECENT));
const tone = (s: string) =>
  s === "succeeded" ? "success" : s === "failed" ? "danger" : s === "running" || s === "checking" ? "info" : "neutral";
</script>

<template>
  <section class="space-y-2" aria-labelledby="stack-restores-title" data-testid="stack-restores">
    <div class="flex flex-wrap items-center justify-between gap-2">
      <h3 id="stack-restores-title" class="flex items-center gap-2 text-lg font-semibold">
        <History class="size-5 text-muted-foreground" aria-hidden="true" />
        {{ t("restore.stackBlock.title") }}
      </h3>
      <UiButton
        v-if="admin"
        variant="secondary"
        size="sm"
        :disabled="!!current"
        data-testid="stack-restore-start"
        @click="router.push({ name: 'restore-wizard', params: { id: stackId } })"
      >
        <RotateCcw class="size-4" aria-hidden="true" />
        {{ t("restore.stackBlock.start") }}
      </UiButton>
    </div>
    <p v-if="error" class="text-sm text-danger" role="alert">{{ error }}</p>
    <p v-else-if="restores === null" role="status" class="text-sm text-muted-foreground">{{ t("common.loading") }}</p>
    <template v-else>
      <UiAlert v-if="current" variant="info" data-testid="stack-restore-current">
        {{ t("restore.stackBlock.inProgress") }}
        <RouterLink :to="{ name: 'restore-run', params: { id: current.id } }" class="font-medium text-primary hover:underline">
          {{ t("restore.stackBlock.open") }}
        </RouterLink>
      </UiAlert>
      <UiAlert v-if="remnants.length" variant="warning" :title="t('restore.stackBlock.remnantsTitle')" data-testid="stack-restore-remnants">
        <p>{{ t("restore.stackBlock.remnantsHelp") }}</p>
        <ul class="mt-1 list-disc pl-5">
          <li v-for="c in remnants" :key="c.id">
            {{ c.node_name ?? c.node_id }}
            <RouterLink
              v-if="c.restore_id"
              :to="{ name: 'restore-run', params: { id: c.restore_id } }"
              class="text-primary hover:underline"
            >
              {{ t("restore.stackBlock.open") }}
            </RouterLink>
          </li>
        </ul>
      </UiAlert>
      <p v-if="!recent.length" class="text-sm text-muted-foreground" data-testid="stack-restores-empty">{{ t("restore.stackBlock.none") }}</p>
      <ul v-else class="space-y-1 text-sm">
        <li v-for="r in recent" :key="r.id" class="flex flex-wrap items-center gap-2" :data-testid="`stack-restore-${r.id}`">
          <UiBadge :tone="tone(state(r))">{{ t(`restore.states.${state(r)}`) }}</UiBadge>
          <RouterLink :to="{ name: 'restore-run', params: { id: r.id } }" class="font-medium text-primary hover:underline">
            {{ formatDateTime(r.created_at, locale) }}
          </RouterLink>
          <span class="text-muted-foreground">
            {{ t(`restore.modes.${r.mode}`) }}<template v-if="r.target_node_name"> · {{ r.target_node_name }}</template>
          </span>
        </li>
      </ul>
      <RouterLink v-if="restores.length > RECENT" :to="{ name: 'restore' }" class="text-sm text-primary hover:underline">
        {{ t("restore.stackBlock.all") }}
      </RouterLink>
    </template>
  </section>
</template>
