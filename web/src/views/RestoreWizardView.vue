<script setup lang="ts">
// The restore wizard (`/stacks/:id/restore`): copy, mode, target, checks, confirmation
// (specification: "copia, modo, destinazione, conferma"). The plan is created on the central
// when the target is chosen; its checks run there and are polled here.
import { computed, onBeforeUnmount, ref, watch } from "vue";
import { useI18n } from "vue-i18n";
import { useRoute, useRouter } from "vue-router";
import { request } from "@/api/client";
import type { BackupCopy, StackSummary } from "@/api/types";
import BrandIllustration from "@/components/BrandIllustration.vue";
import CheckList from "@/components/restore/CheckList.vue";
import StepUpDialog from "@/components/StepUpDialog.vue";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiBadge from "@/components/ui/UiBadge.vue";
import UiButton from "@/components/ui/UiButton.vue";
import UiInput from "@/components/ui/UiInput.vue";
import { errorKey } from "@/lib/errors";
import { formatDateTime } from "@/lib/format";
import {
  checksStale,
  needsStepUp,
  readiness,
  restoresApi,
  summaryLines,
  type RestoreDetail,
  type RestoreMode,
  type RestoreTarget,
} from "@/lib/restores";

const { t, te, locale } = useI18n();
const route = useRoute();
const router = useRouter();
const stackId = computed(() => String(route.params.id));

const step = ref(1);
const stack = ref<StackSummary | null>(null);
const copies = ref<BackupCopy[]>([]);
const copyId = ref<string>("");
/** After a destination change that kept the copies, they sit on several destinations: each
 * copy then names its own (as on the stack's copy list). */
const manyPlaces = computed(() => new Set(copies.value.map((c) => c.destination_id ?? "")).size > 1);
const mode = ref<RestoreMode | "">("");
const targets = ref<Record<RestoreMode, RestoreTarget[]>>({ in_place: [], new_volumes: [], full_stack: [] });
const targetId = ref("");
const plan = ref<RestoreDetail | null>(null);
const error = ref("");
const busy = ref(false);
const accepted = ref<string[]>([]);
const ticked = ref<string[]>([]);
const overwriteFiles = ref(false);
const safetyCopy = ref(true);
const skipUnderstood = ref(false);
const typedName = ref("");
const stepUpOpen = ref(false);
let timer: ReturnType<typeof setTimeout> | undefined;

async function load() {
  try {
    stack.value = await request<StackSummary>("GET", `/stacks/${encodeURIComponent(stackId.value)}`);
    copies.value = await request<BackupCopy[]>("GET", `/stacks/${encodeURIComponent(stackId.value)}/copies`);
    const wanted = typeof route.query.copy === "string" ? route.query.copy : "";
    const newest =
      copies.value.find((c) => c.complete && c.status === "ok" && !c.definition_only) ??
      copies.value.find((c) => c.complete && c.status === "ok") ??
      copies.value[0];
    copyId.value = copies.value.some((c) => c.id === wanted) ? wanted : (newest?.id ?? "");
    for (const m of ["in_place", "new_volumes", "full_stack"] as RestoreMode[]) {
      targets.value[m] = await restoresApi.targets(stackId.value, m);
    }
    // "Retry" and "Restore the safety copy" open a plan made on the central.
    if (typeof route.query.plan === "string") {
      plan.value = await restoresApi.get(route.query.plan);
      mode.value = plan.value.mode;
      copyId.value = plan.value.copy_id ?? copyId.value;
      targetId.value = plan.value.target_node_id;
      safetyCopy.value = !plan.value.skip_safety_copy;
      skipUnderstood.value = plan.value.skip_safety_copy;
      step.value = 4;
      void poll();
    }
  } catch (err) {
    error.value = t(errorKey(err, "restore"));
  }
}
void load();
onBeforeUnmount(() => clearTimeout(timer));

// A copy of a stack with nothing to copy holds its definition only: whole-stack restore only.
const definitionOnly = computed(() => Boolean(copies.value.find((c) => c.id === copyId.value)?.definition_only));
const modeDisabled = computed<Record<RestoreMode, string>>(() => ({
  in_place: definitionOnly.value
    ? t("restore.modeDisabled.definition_only")
    : targets.value.in_place.some((x) => x.eligible)
      ? ""
      : t("restore.modeDisabled.in_place"),
  new_volumes: definitionOnly.value
    ? t("restore.modeDisabled.definition_only")
    : targets.value.new_volumes.some((x) => x.eligible)
      ? ""
      : t("restore.modeDisabled.in_place"),
  full_stack: targets.value.full_stack.some((x) => x.eligible) ? "" : t("restore.modeDisabled.full_stack"),
}));
watch(definitionOnly, (only) => {
  if (only && mode.value && mode.value !== "full_stack") mode.value = "";
});
const nodeChoices = computed(() => (mode.value ? targets.value[mode.value] : []));

async function poll() {
  if (!plan.value) return;
  try {
    plan.value = await restoresApi.get(plan.value.id, { background: true });
  } catch {
    /* next run */
  }
  if (plan.value?.state === "checking") timer = setTimeout(() => void poll(), 2000);
}

async function createPlan() {
  if (!mode.value) return;
  busy.value = true;
  error.value = "";
  try {
    const target = mode.value === "in_place" ? null : targetId.value;
    const { restore_id } = await restoresApi.create({
      stack_id: stackId.value,
      copy_id: copyId.value,
      mode: mode.value,
      target_node_id: target,
    });
    plan.value = await restoresApi.get(restore_id);
    step.value = 4;
    void poll();
  } catch (err) {
    error.value = t(errorKey(err, "restore"));
  } finally {
    busy.value = false;
  }
}

async function saveItems() {
  if (!plan.value) return;
  try {
    plan.value = await restoresApi.patch(plan.value.id, {
      items: plan.value.items.map((i) => ({ kind: i.kind, source: i.source, target: i.target, selected: i.selected, create: i.create })),
    });
    void poll();
  } catch (err) {
    error.value = t(errorKey(err, "restore"));
  }
}

async function checkAgain() {
  if (!plan.value) return;
  plan.value = await restoresApi.check(plan.value.id);
  void poll();
}

async function switchRoute() {
  if (!plan.value) return;
  plan.value = await restoresApi.patch(plan.value.id, { route: "agent_description" });
  void poll();
}

const ready = computed(() =>
  plan.value
    ? readiness(plan.value, {
        accepted: accepted.value,
        ticked: ticked.value,
        overwriteFiles: overwriteFiles.value,
        skipSafety: !safetyCopy.value,
      })
    : null,
);
const stale = computed(() => (plan.value ? checksStale(plan.value, Date.now()) : false));
const copyDate = computed(() => {
  const c = copies.value.find((x) => x.id === copyId.value);
  return formatDateTime(c?.snapshot_time ?? c?.created_at ?? null, locale.value);
});
const targetName = computed(() => nodeChoices.value.find((n) => n.node_id === targetId.value)?.name ?? stack.value?.node_name ?? "");
const originReachable = computed(() => targets.value.in_place.some((x) => x.is_stack_node && x.connected));
const lines = computed(() =>
  plan.value && stack.value
    ? summaryLines(plan.value, {
        stack: stack.value.name,
        node: plan.value.mode === "in_place" ? (stack.value.node_name ?? "") : targetName.value,
        origin: stack.value.node_name ?? "",
        date: copyDate.value,
        originReachable: originReachable.value,
        safetyCopy: safetyCopy.value,
      })
    : [],
);
const nameOk = computed(() => !plan.value || plan.value.mode === "new_volumes" || typedName.value === stack.value?.name);
const canStart = computed(
  () => Boolean(ready.value?.ok) && !stale.value && nameOk.value && (safetyCopy.value || skipUnderstood.value),
);
watch(safetyCopy, (on) => {
  if (on) skipUnderstood.value = false;
});

async function doStart(code?: string) {
  if (!plan.value) return;
  const { operation_id } = await restoresApi.start(
    plan.value.id,
    {
      name: plan.value.mode === "new_volumes" ? undefined : typedName.value,
      skip_safety_copy: plan.value.mode === "in_place" && !safetyCopy.value,
      confirm_nonempty: ticked.value,
      confirm_overwrite_files: overwriteFiles.value,
      accept_warnings: accepted.value,
    },
    code,
  );
  void operation_id;
  await router.push(`/restores/${plan.value.id}`);
}

async function start() {
  if (!plan.value) return;
  error.value = "";
  if (needsStepUp(plan.value.mode)) {
    stepUpOpen.value = true;
    return;
  }
  busy.value = true;
  try {
    await doStart();
  } catch (err) {
    error.value = t(errorKey(err, "restore"));
  } finally {
    busy.value = false;
  }
}

const stepNames = ["copy", "mode", "target", "checks", "confirm"];
</script>

<template>
  <section class="mx-auto max-w-4xl space-y-6">
    <header class="flex items-center gap-6">
      <div class="min-w-0 flex-1 space-y-1">
        <h1 class="text-2xl font-semibold" data-testid="wizard-title">{{ t("restore.title") }}: {{ stack?.name }}</h1>
        <ol class="flex flex-wrap gap-2 text-sm">
          <li
            v-for="(name, i) in stepNames"
            :key="name"
            :class="['rounded-full px-3 py-1', step === i + 1 ? 'bg-primary text-primary-foreground' : 'bg-muted']"
            :aria-current="step === i + 1 ? 'step' : undefined"
          >
            {{ i + 1 }}. {{ t(`restore.wizard.steps.${name}`) }}
          </li>
        </ol>
      </div>
      <BrandIllustration name="restore" class="hidden w-48 shrink-0 md:block" />
    </header>
    <UiAlert v-if="error" variant="error" data-testid="wizard-error">{{ error }}</UiAlert>

    <!-- 1. copy -->
    <section v-if="step === 1" class="space-y-3" data-testid="step-copy">
      <p v-if="!copies.length" class="text-sm">{{ t("restore.wizard.noCopies") }}</p>
      <label v-for="c in copies" :key="c.id" class="flex items-center gap-3 rounded-lg border border-border p-3 text-sm">
        <input v-model="copyId" type="radio" name="copy" :value="c.id" :data-testid="`copy-${c.id}`" />
        <span class="font-medium">{{ formatDateTime(c.snapshot_time ?? c.created_at, locale) }}</span>
        <UiBadge>{{ t(`restore.wizard.copyKinds.${c.kind}`) }}</UiBadge>
        <span v-if="manyPlaces && c.destination_name" class="text-muted-foreground" :data-testid="`copy-destination-${c.id}`">{{ c.destination_name }}</span>
        <UiBadge v-if="!c.complete" tone="warning">{{ t("restore.wizard.incomplete") }}</UiBadge>
        <UiBadge v-if="c.definition_only" tone="info" :data-testid="`copy-definition-only-${c.id}`">{{ t("restore.wizard.definitionOnly") }}</UiBadge>
        <UiBadge v-if="c.status !== 'ok'" tone="info">{{ t("restore.wizard.metaPending") }}</UiBadge>
      </label>
      <UiButton :disabled="!copyId" data-testid="next-copy" @click="step = 2">{{ t("restore.wizard.next") }}</UiButton>
    </section>

    <!-- 2. mode -->
    <section v-else-if="step === 2" class="space-y-3" data-testid="step-mode">
      <label
        v-for="m in ['in_place', 'new_volumes', 'full_stack'] as RestoreMode[]"
        :key="m"
        :class="['block rounded-lg border p-3 text-sm', modeDisabled[m] ? 'opacity-60' : '', 'border-border']"
      >
        <span class="flex items-center gap-2 font-medium">
          <input v-model="mode" type="radio" name="mode" :value="m" :disabled="Boolean(modeDisabled[m])" :data-testid="`mode-${m}`" />
          {{ t(`restore.modes.${m}`) }}
        </span>
        <span class="mt-1 block text-muted-foreground">{{ t(`restore.modeHelp.${m}`) }}</span>
        <span v-if="modeDisabled[m]" class="mt-1 block text-warning-ink" :data-testid="`mode-disabled-${m}`">{{ modeDisabled[m] }}</span>
      </label>
      <div class="flex gap-2">
        <UiButton variant="secondary" @click="step = 1">{{ t("restore.wizard.back") }}</UiButton>
        <UiButton :disabled="!mode" data-testid="next-mode" @click="mode === 'in_place' ? createPlan() : (step = 3)">
          {{ t("restore.wizard.next") }}
        </UiButton>
      </div>
    </section>

    <!-- 3. target node -->
    <section v-else-if="step === 3" class="space-y-3" data-testid="step-target">
      <label
        v-for="n in nodeChoices"
        :key="n.node_id"
        :class="['flex items-center gap-2 rounded-lg border border-border p-3 text-sm', n.eligible ? '' : 'opacity-60']"
      >
        <input v-model="targetId" type="radio" name="target" :value="n.node_id" :disabled="!n.eligible" :data-testid="`target-${n.name}`" />
        <span class="font-medium">{{ n.name }}</span>
        <UiBadge v-if="n.portainer" tone="info">{{ t("restore.wizard.portainer") }}</UiBadge>
        <UiBadge v-if="n.architecture">{{ n.architecture }}</UiBadge>
        <UiBadge v-if="n.is_stack_node">{{ t("restore.wizard.origin") }}</UiBadge>
      </label>
      <div class="flex gap-2">
        <UiButton variant="secondary" @click="step = 2">{{ t("restore.wizard.back") }}</UiButton>
        <UiButton :disabled="!targetId" :loading="busy" data-testid="next-target" @click="createPlan">{{ t("restore.wizard.next") }}</UiButton>
      </div>
    </section>

    <!-- 4. items and checks -->
    <section v-else-if="step === 4 && plan" class="space-y-4" data-testid="step-checks">
      <h2 class="text-lg font-semibold">{{ t("restore.wizard.items") }}</h2>
      <p v-if="definitionOnly" class="text-sm" data-testid="definition-only-items">{{ t("restore.wizard.definitionOnlyItems") }}</p>
      <ul class="space-y-2 text-sm">
        <li v-for="item in plan.items" :key="`${item.kind}:${item.source}`" class="flex flex-wrap items-center gap-3">
          <label class="flex items-center gap-2">
            <input v-model="item.selected" type="checkbox" :disabled="plan.mode !== 'in_place'" @change="saveItems" />
            <span class="font-mono">{{ item.source }}</span>
          </label>
          <label v-if="plan.mode === 'in_place' && item.kind === 'volume' && item.create" class="flex items-center gap-2">
            <input v-model="item.create" type="checkbox" @change="saveItems" />{{ t("restore.wizard.create") }}
          </label>
          <span v-if="plan.mode === 'new_volumes'" class="w-full max-w-sm">
            <UiInput v-model="item.target" :label="t('restore.wizard.newName')" mono @change="saveItems" />
          </span>
        </li>
      </ul>
      <p v-if="plan.mode === 'full_stack' && plan.recreate_route" class="text-sm" data-testid="route">
        {{ t(`restore.wizard.routes.${plan.recreate_route}`) }}
        <span v-if="plan.route_reason && plan.route_reason !== 'chosen'"> — {{ t("restore.wizard.routeReason", { reason: te(`restore.routeReasons.${plan.route_reason}`) ? t(`restore.routeReasons.${plan.route_reason}`) : plan.route_reason }) }}</span>
        <UiButton v-if="plan.recreate_route === 'portainer'" size="sm" variant="ghost" @click="switchRoute">{{ t("restore.wizard.switchRoute") }}</UiButton>
      </p>
      <p v-if="plan.state === 'checking'" class="text-sm" data-testid="checking">{{ t("restore.wizard.checking") }}</p>
      <CheckList v-else v-model:accepted="accepted" v-model:ticked="ticked" v-model:overwrite-files="overwriteFiles" :restore="plan" />
      <UiAlert v-if="plan.state === 'ready' && stale" variant="warning">{{ t("restore.wizard.stale") }}</UiAlert>
      <div class="flex gap-2">
        <UiButton variant="secondary" @click="checkAgain">{{ t("restore.wizard.checkAgain") }}</UiButton>
        <UiButton :disabled="plan.state !== 'ready'" data-testid="next-checks" @click="step = 5">{{ t("restore.wizard.next") }}</UiButton>
      </div>
    </section>

    <!-- 5. confirm -->
    <section v-else-if="step === 5 && plan" class="space-y-4" data-testid="step-confirm">
      <h2 class="text-lg font-semibold">{{ t("restore.wizard.summaryTitle") }}</h2>
      <ol class="list-decimal space-y-1 pl-5 text-sm" data-testid="summary">
        <li v-for="line in lines" :key="line.key">{{ t(line.key, line.params) }}</li>
      </ol>
      <div v-if="plan.mode === 'in_place'" class="space-y-2 text-sm">
        <label class="flex items-center gap-2"><input v-model="safetyCopy" type="checkbox" data-testid="safety-copy" />{{ t("restore.wizard.safetyCopy") }}</label>
        <label v-if="!safetyCopy" class="flex items-center gap-2">
          <input v-model="skipUnderstood" type="checkbox" data-testid="skip-understood" />{{ t("restore.wizard.skipConfirm") }}
        </label>
      </div>
      <UiInput v-if="plan.mode !== 'new_volumes'" v-model="typedName" :label="t('restore.wizard.typeName')" data-testid="typed-name" autocomplete="off" />
      <div class="flex gap-2">
        <UiButton variant="secondary" @click="step = 4">{{ t("restore.wizard.back") }}</UiButton>
        <UiButton variant="danger" :disabled="!canStart" :loading="busy" data-testid="start" @click="start">{{ t("restore.wizard.start") }}</UiButton>
      </div>
    </section>

    <StepUpDialog
      v-if="plan"
      v-model:open="stepUpOpen"
      :summary="t('restore.wizard.startSummary', { stack: stack?.name ?? '', mode: t(`restore.modes.${plan.mode}`) })"
      :action="(code: string) => doStart(code)"
      error-context="restore"
      danger
    />
  </section>
</template>
