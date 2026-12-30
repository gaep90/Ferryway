<script setup lang="ts">
import { FlaskConical, ShieldCheck } from "@lucide/vue";
import { computed, ref, watch } from "vue";
import { useI18n } from "vue-i18n";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiBadge from "@/components/ui/UiBadge.vue";
import UiButton from "@/components/ui/UiButton.vue";
import { errorKey } from "@/lib/errors";
import { formatBytes, formatDateTime, formatDuration, formatNumber } from "@/lib/format";
import { usePolling } from "@/lib/polling";
import { OUTCOME_TONE, type RestoreTest, restoreTestErrorKey, restoreTestsApi } from "@/lib/restoreTests";

/** "Last tested restore" of the stack page (phase 3): the last outcome, the ones before it and,
 * for administrators, "test now". */
const props = defineProps<{ stackId: string; admin: boolean }>();
const { t, locale } = useI18n();

const EARLIER = 5;
const tests = ref<RestoreTest[] | null>(null);
const error = ref("");
const startError = ref("");
const starting = ref(false);

async function load({ background }: { background: boolean }) {
  try {
    tests.value = await restoreTestsApi.list(props.stackId, { background });
    error.value = "";
  } catch (err) {
    error.value = t(errorKey(err));
  }
}
const { refresh } = usePolling(load, 10_000);
watch(
  () => props.stackId,
  () => {
    tests.value = null;
    startError.value = "";
    void refresh();
  },
);

const running = computed(() => tests.value?.find((x) => x.outcome === "open") ?? null);
/** A test that did not run or was cancelled says nothing about the copy: it is not "the last". */
const last = computed(() => tests.value?.find((x) => x.outcome === "passed" || x.outcome === "failed") ?? null);
const earlier = computed(() =>
  (tests.value ?? []).filter((x) => x !== last.value && x !== running.value).slice(0, EARLIER),
);

function detail(x: RestoreTest): string {
  if (x.files === null || !x.finished_at) return "";
  const ms = Date.parse(x.finished_at) - Date.parse(x.started_at ?? x.created_at);
  return t("restoreTest.detail", {
    files: formatNumber(x.files, locale.value),
    size: formatBytes(x.bytes, locale.value),
    duration: formatDuration(ms, locale.value),
  });
}

async function start() {
  startError.value = "";
  starting.value = true;
  try {
    await restoreTestsApi.start(props.stackId);
    await refresh();
  } catch (err) {
    startError.value = t(restoreTestErrorKey(err));
  } finally {
    starting.value = false;
  }
}
</script>

<template>
  <section class="space-y-2" aria-labelledby="stack-restore-tests-title" data-testid="stack-restore-tests">
    <div class="flex flex-wrap items-center justify-between gap-2">
      <h3 id="stack-restore-tests-title" class="flex items-center gap-2 text-lg font-semibold">
        <ShieldCheck class="size-5 text-muted-foreground" aria-hidden="true" />
        {{ t("restoreTest.title") }}
      </h3>
      <UiButton
        v-if="admin"
        variant="secondary"
        size="sm"
        :disabled="!!running"
        :loading="starting"
        data-testid="restore-test-start"
        @click="start"
      >
        <FlaskConical class="size-4" aria-hidden="true" />
        {{ t("restoreTest.start") }}
      </UiButton>
    </div>
    <p class="text-sm text-muted-foreground">{{ t("restoreTest.intro") }}</p>
    <UiAlert v-if="startError" variant="error" data-testid="restore-test-error">{{ startError }}</UiAlert>
    <p v-if="error" class="text-sm text-danger" role="alert">{{ error }}</p>
    <p v-else-if="tests === null" role="status" class="text-sm text-muted-foreground">{{ t("common.loading") }}</p>
    <template v-else>
      <UiAlert v-if="running" variant="info" data-testid="restore-test-running">
        {{ t("restoreTest.running") }}
        <RouterLink
          v-if="running.operation_id"
          :to="{ name: 'operation', params: { id: running.operation_id } }"
          class="font-medium text-primary hover:underline"
        >
          {{ t("restoreTest.details") }}
        </RouterLink>
      </UiAlert>
      <p v-if="!last" class="text-sm text-muted-foreground" data-testid="restore-test-none">{{ t("restoreTest.none") }}</p>
      <div v-else class="space-y-1 text-sm" data-testid="restore-test-last">
        <p class="flex flex-wrap items-center gap-2">
          <UiBadge :tone="OUTCOME_TONE[last.outcome]">{{ t(`restoreTest.outcomes.${last.outcome}`) }}</UiBadge>
          <span class="font-medium">{{ formatDateTime(last.finished_at, locale) }}</span>
          <span class="text-muted-foreground">
            {{ t("restoreTest.copyOf", { date: formatDateTime(last.copy_time, locale) }) }}<template v-if="last.node_name"> · {{ last.node_name }}</template><template v-if="detail(last)"> · {{ detail(last) }}</template>
          </span>
        </p>
        <p v-if="last.reason" class="text-danger">{{ t(`alerts.restoreTestReasons.${last.reason}`) }}</p>
      </div>
      <details v-if="earlier.length" class="text-sm">
        <summary class="cursor-pointer text-primary">{{ t("restoreTest.history") }}</summary>
        <ul class="mt-2 space-y-1">
          <li v-for="x in earlier" :key="x.id" class="flex flex-wrap items-center gap-2">
            <UiBadge :tone="OUTCOME_TONE[x.outcome]">{{ t(`restoreTest.outcomes.${x.outcome}`) }}</UiBadge>
            <span>{{ formatDateTime(x.finished_at ?? x.created_at, locale) }}</span>
            <span v-if="x.reason" class="text-muted-foreground">{{ t(`alerts.restoreTestReasons.${x.reason}`) }}</span>
          </li>
        </ul>
      </details>
    </template>
  </section>
</template>
