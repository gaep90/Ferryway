<script setup lang="ts">
import { HardDrive } from "@lucide/vue";
import { computed, ref, watch } from "vue";
import { useI18n } from "vue-i18n";
import { useRouter } from "vue-router";
import { ApiError, StepUpError } from "@/api/client";
import { type Destination, destinationsApi, type KeptElsewhere, type Repository } from "@/api/destinations";
import StepUpDialog from "@/components/StepUpDialog.vue";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiBadge from "@/components/ui/UiBadge.vue";
import UiButton from "@/components/ui/UiButton.vue";
import UiInput from "@/components/ui/UiInput.vue";
import UiSelect from "@/components/ui/UiSelect.vue";
import { destinationErrorKey, oldCopiesErrorKey } from "@/lib/destinations";
import { MAINTENANCE_POLL_MS } from "@/lib/maintenance";
import { type PollRun, usePolling } from "@/lib/polling";

/** The one destination of a stack (owner decision: several destinations, one per stack), and
 * the state of its repository there. When the stack has copies, a change asks each time
 * (owner decision of 11 Dec): move them (step-up code and the stack name; an operation) or
 * keep them on the old destination, where they stay listed and restorable. Copies kept there
 * may later be deleted by hand (owner decision of 15 Dec): the stack name, then a step-up
 * code; an operation. */
const props = withDefaults(defineProps<{ stackId: string; admin: boolean; stackName?: string }>(), {
  stackName: "",
});
const { t } = useI18n();
const router = useRouter();

const destinations = ref<Destination[]>([]);
const current = ref<string | null>(null);
const chosen = ref("");
const repository = ref<Repository | null>(null);
const copies = ref(0);
const changeOperation = ref<string | null>(null);
const keptElsewhere = ref<KeptElsewhere[]>([]);
const loaded = ref(false);
const loadError = ref("");
const busy = ref(false);
const message = ref<{ ok: boolean; text: string } | null>(null);
// Nothing chosen beforehand: the administrator chooses each time (owner decision of 11 Dec).
const choice = ref<"move" | "keep" | null>(null);
const typedName = ref("");
const nameError = ref("");
const stepUpOpen = ref(false);
// Deleting the copies left on an old destination: which one, and the stack name typed again.
const oldTarget = ref<KeptElsewhere | null>(null);
const oldName = ref("");
const oldNameError = ref("");
const oldStepUpOpen = ref(false);
const oldNames = computed(() => ({ name: props.stackName, from: oldTarget.value?.destination_name ?? "" }));
// A new destination pick starts the choice again: an earlier move or keep is never carried over.
watch(chosen, () => {
  choice.value = null;
  typedName.value = "";
  nameError.value = "";
});

async function load(run: PollRun = { background: false }) {
  const { background } = run;
  try {
    const [list, link, repos] = await Promise.all([
      destinationsApi.list({ background }),
      destinationsApi.stackDestination(props.stackId, { background }),
      destinationsApi.repositories({ stack_id: props.stackId }, { background }),
    ]);
    destinations.value = list.filter((d) => d.role === "primary");
    // A destination picked but not saved yet stays picked while the page refreshes.
    const picked = background && chosen.value !== (current.value ?? "");
    current.value = link.destination_id;
    if (!picked) chosen.value = link.destination_id ?? "";
    copies.value = link.copies ?? 0;
    changeOperation.value = link.change_operation_id ?? null;
    keptElsewhere.value = link.kept_elsewhere ?? [];
    repository.value = repos.find((r) => r.destination_id === link.destination_id) ?? null;
    loaded.value = true;
    loadError.value = "";
  } catch (err) {
    loadError.value = t(destinationErrorKey(err));
  }
}
usePolling(load, MAINTENANCE_POLL_MS);

const options = computed(() => [
  ...(current.value ? [] : [{ value: "", label: t("destinations.stack.placeholder") }]),
  ...destinations.value.map((d) => ({ value: d.id, label: d.name })),
]);
const nameOf = (id: string | null) => destinations.value.find((d) => d.id === id)?.name ?? "";
const currentName = computed(() => nameOf(current.value));
const chosenName = computed(() => nameOf(chosen.value));
const repoTone = { ready: "success", missing: "warning", password_mismatch: "danger", unreachable: "danger", check_failed: "danger" } as const;
/** A change of a stack with copies on its current destination needs the choice. */
const needsChoice = computed(() => !!current.value && !!chosen.value && chosen.value !== current.value && copies.value > 0);
const names = computed(() => ({ n: copies.value, from: currentName.value, to: chosenName.value, name: props.stackName }));

async function save() {
  if (!chosen.value || chosen.value === current.value) return;
  if (needsChoice.value && choice.value === null) return;
  message.value = null;
  if (needsChoice.value && choice.value === "move") {
    if (typedName.value !== props.stackName) {
      nameError.value = t("destinations.change.nameMismatch", { name: props.stackName });
      return;
    }
    nameError.value = "";
    stepUpOpen.value = true;
    return;
  }
  busy.value = true;
  const from = currentName.value;
  try {
    await destinationsApi.setStackDestination(props.stackId, chosen.value, needsChoice.value);
    message.value = {
      ok: true,
      text: needsChoice.value ? t("destinations.change.kept", { from }) : t("destinations.stack.saved"),
    };
    await load();
  } catch (err) {
    message.value = { ok: false, text: t(destinationErrorKey(err)) };
    // The copy count of the page is out of date (a backup ended or is running meanwhile):
    // read it again and keep the pick, so the move or keep choice shows when copies exist.
    if (err instanceof ApiError && (err.code === "stack_has_copies" || err.code === "backup_in_progress")) {
      const wanted = chosen.value;
      await load();
      if (destinations.value.some((d) => d.id === wanted)) chosen.value = wanted;
    }
  } finally {
    busy.value = false;
  }
}

async function move(code: string) {
  try {
    const out = await destinationsApi.moveStack(props.stackId, chosen.value, typedName.value, code);
    message.value = { ok: true, text: t("destinations.change.started") };
    await router.push({ name: "operation", params: { id: out.operation_id } });
  } catch (err) {
    // A refused code is shown in the dialog; any other refusal here.
    if (err instanceof StepUpError) throw err;
    // Here the typed name is the stack's (the shared code means the destination's elsewhere).
    message.value =
      err instanceof ApiError && err.code === "name_mismatch"
        ? { ok: false, text: t("destinations.change.nameMismatch", { name: props.stackName }) }
        : { ok: false, text: t(destinationErrorKey(err)) };
  }
}

function askOldCopies(k: KeptElsewhere) {
  oldTarget.value = k;
  oldName.value = "";
  oldNameError.value = "";
  message.value = null;
}

function confirmOldCopies() {
  if (oldName.value !== props.stackName) {
    oldNameError.value = t("destinations.change.nameMismatch", { name: props.stackName });
    return;
  }
  oldNameError.value = "";
  oldStepUpOpen.value = true;
}

async function deleteOldCopies(code: string) {
  const target = oldTarget.value;
  if (!target) return;
  try {
    const out = await destinationsApi.deleteOldCopies(props.stackId, target.destination_id, oldName.value, code);
    message.value = { ok: true, text: t("destinations.oldCopies.started") };
    oldTarget.value = null;
    await router.push({ name: "operation", params: { id: out.operation_id } });
  } catch (err) {
    // A refused code is shown in the dialog; any other refusal here.
    if (err instanceof StepUpError) throw err;
    message.value =
      err instanceof ApiError && err.code === "name_mismatch"
        ? { ok: false, text: t("destinations.change.nameMismatch", { name: props.stackName }) }
        : { ok: false, text: t(oldCopiesErrorKey(err)) };
  }
}

async function createRepository() {
  busy.value = true;
  message.value = null;
  try {
    const out = await destinationsApi.createRepository(props.stackId);
    repository.value = out.repository;
    message.value = out.repository.status === "ready" ? { ok: true, text: t("destinations.stack.created") } : null;
  } catch (err) {
    message.value = { ok: false, text: t(destinationErrorKey(err)) };
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <section class="space-y-3" aria-labelledby="stack-destination-title" data-testid="stack-destination">
    <h2 id="stack-destination-title" class="flex items-center gap-2 text-base font-semibold">
      <HardDrive class="size-4 text-muted-foreground" aria-hidden="true" />
      {{ t("destinations.stack.title") }}
    </h2>
    <p class="text-sm text-muted-foreground">{{ t("destinations.stack.intro") }}</p>
    <template v-if="loaded">
      <UiAlert v-if="!current" variant="warning" data-testid="stack-destination-none">{{ t("destinations.stack.none") }}</UiAlert>
      <p v-else class="text-sm" data-testid="stack-destination-current">{{ currentName }}</p>
      <UiAlert v-if="changeOperation" variant="info" data-testid="stack-destination-change-running">
        {{ t("destinations.change.inProgress") }}
        <RouterLink :to="{ name: 'operation', params: { id: changeOperation } }" class="ml-1 text-primary hover:underline">
          {{ t("destinations.change.openOperation") }}
        </RouterLink>
      </UiAlert>
      <p v-if="admin && destinations.length === 0" class="text-sm text-muted-foreground">{{ t("destinations.stack.noDestinations") }}</p>
      <div v-else-if="admin && !changeOperation" class="space-y-3">
        <div class="flex flex-wrap items-end gap-2">
          <div class="min-w-[14rem]">
            <UiSelect v-model="chosen" :label="t('destinations.stack.choose')" :options="options" data-testid="stack-destination-select" />
          </div>
          <UiButton
            v-if="!needsChoice"
            :loading="busy"
            :disabled="!chosen || chosen === current"
            data-testid="stack-destination-save"
            @click="save"
          >
            {{ t("destinations.stack.save") }}
          </UiButton>
        </div>
        <fieldset v-if="needsChoice" class="space-y-3 rounded-xl border border-border bg-card p-4" data-testid="stack-destination-choice">
          <legend class="px-1 text-sm font-medium">{{ t("destinations.change.choiceTitle", names) }}</legend>
          <label class="flex items-start gap-2 text-sm">
            <input v-model="choice" type="radio" name="copies-choice" value="move" class="mt-0.5 size-4 accent-primary" data-testid="choice-move" />
            <span>
              <span class="font-medium">{{ t("destinations.change.move", names) }}</span>
              <span class="block text-muted-foreground">{{ t("destinations.change.moveHint", names) }}</span>
            </span>
          </label>
          <label class="flex items-start gap-2 text-sm">
            <input v-model="choice" type="radio" name="copies-choice" value="keep" class="mt-0.5 size-4 accent-primary" data-testid="choice-keep" />
            <span>
              <span class="font-medium">{{ t("destinations.change.keep", names) }}</span>
              <span class="block text-muted-foreground">{{ t("destinations.change.keepHint", names) }}</span>
            </span>
          </label>
          <UiInput
            v-if="choice === 'move'"
            v-model="typedName"
            :label="t('destinations.change.nameLabel', names)"
            :error="nameError"
            autocomplete="off"
            data-testid="choice-name"
          />
          <UiButton
            :loading="busy"
            :disabled="choice === null"
            :variant="choice === 'move' ? 'danger' : 'primary'"
            data-testid="stack-destination-apply"
            @click="save"
          >
            {{ choice === "move" ? t("destinations.change.moveButton") : t("destinations.change.keepButton") }}
          </UiButton>
        </fieldset>
      </div>
      <ul v-if="keptElsewhere.length" class="space-y-2 text-sm text-muted-foreground" data-testid="stack-destination-kept">
        <li v-for="k in keptElsewhere" :key="k.destination_id" class="flex flex-wrap items-center gap-2">
          <span>
            <template v-if="k.copies">{{ t(k.scheduled ? "destinations.stack.scheduled" : "destinations.stack.kept", { name: k.destination_name, n: k.copies }) }}</template>
            <template v-if="k.missing">{{ " " }}{{ t("destinations.stack.keptMissing", { name: k.destination_name, n: k.missing }) }}</template>
          </span>
          <UiButton
            v-if="admin && !k.scheduled && !changeOperation && oldTarget?.destination_id !== k.destination_id"
            variant="secondary"
            size="sm"
            data-testid="old-copies-delete"
            @click="askOldCopies(k)"
          >
            {{ t("destinations.oldCopies.button") }}
          </UiButton>
        </li>
      </ul>
      <fieldset
        v-if="admin && oldTarget && !changeOperation"
        class="space-y-3 rounded-xl border border-border bg-card p-4"
        data-testid="old-copies-confirm"
      >
        <legend class="px-1 text-sm font-medium">{{ t("destinations.oldCopies.confirm", oldNames) }}</legend>
        <p class="text-sm text-muted-foreground">{{ t("destinations.oldCopies.hint", oldNames) }}</p>
        <UiInput
          v-model="oldName"
          :label="t('destinations.oldCopies.nameLabel', oldNames)"
          :error="oldNameError"
          autocomplete="off"
          data-testid="old-copies-name"
        />
        <div class="flex flex-wrap gap-2">
          <UiButton variant="danger" data-testid="old-copies-apply" @click="confirmOldCopies">
            {{ t("destinations.oldCopies.confirm", oldNames) }}
          </UiButton>
          <UiButton variant="secondary" data-testid="old-copies-cancel" @click="oldTarget = null">
            {{ t("destinations.oldCopies.cancel") }}
          </UiButton>
        </div>
      </fieldset>
      <p v-if="repository" class="flex items-center gap-2 text-sm" data-testid="stack-repository">
        <UiBadge :tone="repoTone[repository.status]">
          {{ t("destinations.stack.repository", { status: t(`destinations.repositories.statuses.${repository.status}`) }) }}
        </UiBadge>
      </p>
      <div v-else-if="current" class="flex flex-wrap items-center gap-2 text-sm">
        <span class="text-muted-foreground">{{ t("destinations.stack.noRepository") }}</span>
        <UiButton v-if="admin" variant="secondary" size="sm" :loading="busy" data-testid="stack-repository-create" @click="createRepository">
          {{ t("destinations.stack.createRepository") }}
        </UiButton>
      </div>
    </template>
    <UiAlert v-if="loadError && !loaded" variant="error" data-testid="stack-destination-load-error">{{ loadError }}</UiAlert>
    <UiAlert v-if="message" :variant="message.ok ? 'success' : 'error'">{{ message.text }}</UiAlert>
    <StepUpDialog
      v-model:open="stepUpOpen"
      :summary="t('destinations.change.stepUpSummary', names)"
      :action="move"
      :confirm-label="t('destinations.change.moveButton')"
      danger
    />
    <StepUpDialog
      v-model:open="oldStepUpOpen"
      :summary="t('destinations.oldCopies.stepUpSummary', oldNames)"
      :action="deleteOldCopies"
      :confirm-label="t('destinations.oldCopies.confirm', oldNames)"
      danger
    />
  </section>
</template>
