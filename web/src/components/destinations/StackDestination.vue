<script setup lang="ts">
import { HardDrive } from "@lucide/vue";
import { computed, onMounted, ref } from "vue";
import { useI18n } from "vue-i18n";
import { type Destination, destinationsApi, type Repository } from "@/api/destinations";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiBadge from "@/components/ui/UiBadge.vue";
import UiButton from "@/components/ui/UiButton.vue";
import UiSelect from "@/components/ui/UiSelect.vue";
import { destinationErrorKey } from "@/lib/destinations";

/** The one destination of a stack (owner decision: several destinations, one per stack), and
 * the state of its repository there. */
const props = defineProps<{ stackId: string; admin: boolean }>();
const { t } = useI18n();

const destinations = ref<Destination[]>([]);
const current = ref<string | null>(null);
const chosen = ref("");
const repository = ref<Repository | null>(null);
const loaded = ref(false);
const busy = ref(false);
const message = ref<{ ok: boolean; text: string } | null>(null);

async function load() {
  try {
    const [list, link, repos] = await Promise.all([
      destinationsApi.list(),
      destinationsApi.stackDestination(props.stackId),
      destinationsApi.repositories({ stack_id: props.stackId }),
    ]);
    destinations.value = list.filter((d) => d.role === "primary");
    current.value = link.destination_id;
    chosen.value = link.destination_id ?? "";
    repository.value = repos.find((r) => r.destination_id === link.destination_id) ?? null;
    loaded.value = true;
  } catch (err) {
    message.value = { ok: false, text: t(destinationErrorKey(err)) };
  }
}
onMounted(load);

const options = computed(() => [
  ...(current.value ? [] : [{ value: "", label: t("destinations.stack.placeholder") }]),
  ...destinations.value.map((d) => ({ value: d.id, label: d.name })),
]);
const currentName = computed(() => destinations.value.find((d) => d.id === current.value)?.name ?? "");
const repoTone = { ready: "success", missing: "warning", password_mismatch: "danger", unreachable: "danger", check_failed: "danger" } as const;

async function save() {
  if (!chosen.value || chosen.value === current.value) return;
  busy.value = true;
  message.value = null;
  try {
    await destinationsApi.setStackDestination(props.stackId, chosen.value);
    message.value = { ok: true, text: t("destinations.stack.saved") };
    await load();
  } catch (err) {
    message.value = { ok: false, text: t(destinationErrorKey(err)) };
  } finally {
    busy.value = false;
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
      <HardDrive class="size-4 text-zinc-500" aria-hidden="true" />
      {{ t("destinations.stack.title") }}
    </h2>
    <p class="text-sm text-zinc-600 dark:text-zinc-400">{{ t("destinations.stack.intro") }}</p>
    <template v-if="loaded">
      <UiAlert v-if="!current" variant="warning" data-testid="stack-destination-none">{{ t("destinations.stack.none") }}</UiAlert>
      <p v-else class="text-sm" data-testid="stack-destination-current">{{ currentName }}</p>
      <p v-if="admin && destinations.length === 0" class="text-sm text-zinc-600 dark:text-zinc-400">{{ t("destinations.stack.noDestinations") }}</p>
      <div v-else-if="admin" class="flex flex-wrap items-end gap-2">
        <div class="min-w-[14rem]">
          <UiSelect v-model="chosen" :label="t('destinations.stack.choose')" :options="options" data-testid="stack-destination-select" />
        </div>
        <UiButton :loading="busy" :disabled="!chosen || chosen === current" data-testid="stack-destination-save" @click="save">
          {{ t("destinations.stack.save") }}
        </UiButton>
      </div>
      <p v-if="repository" class="flex items-center gap-2 text-sm" data-testid="stack-repository">
        <UiBadge :tone="repoTone[repository.status]">
          {{ t("destinations.stack.repository", { status: t(`destinations.repositories.statuses.${repository.status}`) }) }}
        </UiBadge>
      </p>
      <div v-else-if="current" class="flex flex-wrap items-center gap-2 text-sm">
        <span class="text-zinc-600 dark:text-zinc-400">{{ t("destinations.stack.noRepository") }}</span>
        <UiButton v-if="admin" variant="secondary" size="sm" :loading="busy" data-testid="stack-repository-create" @click="createRepository">
          {{ t("destinations.stack.createRepository") }}
        </UiButton>
      </div>
    </template>
    <UiAlert v-if="message" :variant="message.ok ? 'success' : 'error'">{{ message.text }}</UiAlert>
  </section>
</template>
