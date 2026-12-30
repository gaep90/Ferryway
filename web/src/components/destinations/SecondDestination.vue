<script setup lang="ts">
import { Copy } from "@lucide/vue";
import { computed, ref } from "vue";
import { useI18n } from "vue-i18n";
import { type Destination, destinationsApi } from "@/api/destinations";
import { StepUpError } from "@/api/client";
import StepUpDialog from "@/components/StepUpDialog.vue";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiButton from "@/components/ui/UiButton.vue";
import UiInput from "@/components/ui/UiInput.vue";
import UiSelect from "@/components/ui/UiSelect.vue";
import { useLocale } from "@/i18n";
import { operationReasonKey } from "@/lib/activity";
import { formatDateTime } from "@/lib/format";
import { MAINTENANCE_POLL_MS } from "@/lib/maintenance";
import { type PollRun, usePolling } from "@/lib/polling";
import { type SecondDestination, secondDestinationApi, secondErrorKey } from "@/lib/secondDestination";

/** The second destination of a stack (owner decision of 28 Dec: chosen stack by stack). The
 * central copies each backup there once the stack runs again. If the main destination is lost,
 * an administrator makes this one the main (the stack name and a step-up code). */
const props = defineProps<{ stackId: string; stackName: string; admin: boolean }>();
const { t, te } = useI18n();
const { locale } = useLocale();

const second = ref<SecondDestination | null>(null);
const mainId = ref<string | null>(null);
const destinations = ref<Destination[]>([]);
const chosen = ref("");
const loadError = ref("");
const busy = ref(false);
const message = ref<{ ok: boolean; text: string } | null>(null);
const asking = ref<"remove" | "promote" | null>(null);
const typedName = ref("");
const nameError = ref("");
const stepUpOpen = ref(false);

async function load(run: PollRun = { background: false }) {
  const { background } = run;
  try {
    const [state, list, main] = await Promise.all([
      secondDestinationApi.get(props.stackId, { background }),
      destinationsApi.list({ background }),
      destinationsApi.stackDestination(props.stackId, { background }),
    ]);
    second.value = state;
    destinations.value = list;
    mainId.value = main.destination_id;
    loadError.value = "";
  } catch (err) {
    loadError.value = t(secondErrorKey(err));
  }
}
usePolling(load, MAINTENANCE_POLL_MS);

const linked = computed(() => !!second.value?.destination_id);
const options = computed(() => [
  { value: "", label: t("secondDestination.placeholder") },
  ...destinations.value.filter((d) => d.enabled && d.id !== mainId.value).map((d) => ({ value: d.id, label: d.name })),
]);
const names = computed(() => ({ name: second.value?.destination_name ?? "", stack: props.stackName }));
const reason = computed(() => {
  const code = second.value?.last_reason;
  if (!code) return "";
  const key = operationReasonKey("copy.second", code, te);
  return key ? t(key) : code;
});
const shown = 5;

async function run(action: () => Promise<unknown>, done: string) {
  busy.value = true;
  message.value = null;
  try {
    await action();
    message.value = { ok: true, text: done };
    asking.value = null;
    chosen.value = "";
    await load();
  } catch (err) {
    message.value = { ok: false, text: t(secondErrorKey(err)) };
  } finally {
    busy.value = false;
  }
}
const choose = () => run(() => secondDestinationApi.choose(props.stackId, chosen.value), t("secondDestination.chosen"));
const remove = () => run(() => secondDestinationApi.remove(props.stackId), t("secondDestination.removed", names.value));

function ask(what: "remove" | "promote") {
  asking.value = what;
  typedName.value = "";
  nameError.value = "";
  message.value = null;
}
function confirmPromote() {
  nameError.value = typedName.value === props.stackName ? "" : t("secondDestination.errors.name_mismatch");
  if (!nameError.value) stepUpOpen.value = true;
}
async function promote(code: string) {
  const done = t("secondDestination.promoted", names.value);
  try {
    await secondDestinationApi.promote(props.stackId, typedName.value, code);
    message.value = { ok: true, text: done };
    asking.value = null;
    await load();
  } catch (err) {
    if (err instanceof StepUpError) throw err; // shown in the dialog
    message.value = { ok: false, text: t(secondErrorKey(err)) };
  }
}
</script>

<template>
  <section class="space-y-3" aria-labelledby="second-destination-title" data-testid="second-destination">
    <h2 id="second-destination-title" class="flex items-center gap-2 text-base font-semibold">
      <Copy class="size-4 text-muted-foreground" aria-hidden="true" />
      {{ t("secondDestination.title") }}
    </h2>
    <p class="text-sm text-muted-foreground">{{ t("secondDestination.intro") }}</p>
    <UiAlert v-if="loadError && !second" variant="error">{{ loadError }}</UiAlert>
    <template v-if="second && linked">
      <p class="text-sm" data-testid="second-current">
        <span class="font-medium">{{ second.destination_name }}</span>
        <span class="ml-2 text-muted-foreground">{{ t("secondDestination.copies", { n: second.copies }) }}</span>
      </p>
      <p v-if="second.operation_id" class="text-sm" data-testid="second-running">
        {{ t("secondDestination.running") }}
        <RouterLink :to="{ name: 'operation', params: { id: second.operation_id } }" class="ml-1 text-primary hover:underline">
          {{ t("secondDestination.open") }}
        </RouterLink>
      </p>
      <p v-else-if="second.missing" class="text-sm text-muted-foreground" data-testid="second-missing">
        {{ t("secondDestination.missing", { n: second.missing }) }}
      </p>
      <p v-else class="text-sm text-muted-foreground" data-testid="second-complete">{{ t("secondDestination.complete") }}</p>
      <UiAlert v-if="second.last_reason && second.last_failure_at" variant="warning" data-testid="second-failed">
        <p>{{ t("secondDestination.failed", { date: formatDateTime(second.last_failure_at, locale) }) }} {{ reason }}</p>
        <p v-if="second.next_try_at" class="mt-1">{{ t("secondDestination.retry", { date: formatDateTime(second.next_try_at, locale) }) }}</p>
      </UiAlert>
      <div v-if="admin && !asking && !second.operation_id" class="flex flex-wrap gap-2">
        <UiButton variant="secondary" size="sm" :disabled="second.copies === 0" data-testid="second-promote" @click="ask('promote')">
          {{ t("secondDestination.promote") }}
        </UiButton>
        <UiButton variant="secondary" size="sm" data-testid="second-remove" @click="ask('remove')">{{ t("secondDestination.remove") }}</UiButton>
      </div>
      <fieldset v-if="asking === 'remove'" class="space-y-3 rounded-xl border border-border bg-card p-4" data-testid="second-remove-confirm">
        <legend class="px-1 text-sm font-medium">{{ t("secondDestination.removeTitle", names) }}</legend>
        <p class="text-sm text-muted-foreground">{{ t("secondDestination.removeHint", names) }}</p>
        <div class="flex flex-wrap gap-2">
          <UiButton :loading="busy" data-testid="second-remove-apply" @click="remove">{{ t("secondDestination.remove") }}</UiButton>
          <UiButton variant="secondary" @click="asking = null">{{ t("secondDestination.cancel") }}</UiButton>
        </div>
      </fieldset>
      <fieldset v-if="asking === 'promote'" class="space-y-3 rounded-xl border border-border bg-card p-4" data-testid="second-promote-confirm">
        <legend class="px-1 text-sm font-medium">{{ t("secondDestination.promoteTitle", names) }}</legend>
        <p class="text-sm text-muted-foreground">{{ t("secondDestination.promoteHint", names) }}</p>
        <div v-if="second.missing" class="text-sm" data-testid="second-only-main">
          <p>{{ t("secondDestination.onlyMain", { n: second.missing }) }}</p>
          <ul class="mt-1 list-disc pl-5 text-muted-foreground">
            <li v-for="c in second.missing_copies.slice(0, shown)" :key="c.id">{{ formatDateTime(c.created_at, locale) }}</li>
            <li v-if="second.missing > shown">{{ t("secondDestination.more", { n: second.missing - shown }) }}</li>
          </ul>
        </div>
        <UiInput
          v-model="typedName"
          :label="t('secondDestination.nameLabel', names)"
          :error="nameError"
          autocomplete="off"
          data-testid="second-promote-name"
        />
        <div class="flex flex-wrap gap-2">
          <UiButton data-testid="second-promote-apply" @click="confirmPromote">{{ t("secondDestination.promote") }}</UiButton>
          <UiButton variant="secondary" @click="asking = null">{{ t("secondDestination.cancel") }}</UiButton>
        </div>
      </fieldset>
    </template>
    <template v-else-if="second">
      <p v-if="!mainId" class="text-sm text-muted-foreground">{{ t("secondDestination.errors.no_main_destination") }}</p>
      <p v-else-if="options.length === 1" class="text-sm text-muted-foreground" data-testid="second-no-other">{{ t("secondDestination.noOther") }}</p>
      <div v-else-if="admin" class="flex flex-wrap items-end gap-2">
        <div class="min-w-[14rem]">
          <UiSelect v-model="chosen" :label="t('secondDestination.choose')" :options="options" data-testid="second-select" />
        </div>
        <UiButton :loading="busy" :disabled="!chosen" data-testid="second-save" @click="choose">{{ t("secondDestination.save") }}</UiButton>
      </div>
      <p v-else class="text-sm text-muted-foreground">{{ t("secondDestination.none") }}</p>
    </template>
    <UiAlert v-if="message" :variant="message.ok ? 'success' : 'error'" data-testid="second-message">{{ message.text }}</UiAlert>
    <StepUpDialog
      v-model:open="stepUpOpen"
      :summary="t('secondDestination.stepUpSummary', names)"
      :action="promote"
      :confirm-label="t('secondDestination.promote')"
    />
  </section>
</template>
