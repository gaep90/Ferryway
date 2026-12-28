<script setup lang="ts">
import {
  ArchiveX,
  Cable,
  ChevronDown,
  ChevronRight,
  CircleCheck,
  CircleOff,
  CircleX,
  HardDrive,
  Pencil,
  Plus,
  Power, Replace,
  Trash2,
  TriangleAlert,
} from "@lucide/vue";
import { onMounted, reactive, ref } from "vue";
import { useI18n } from "vue-i18n";
import { type Destination, destinationsApi, type Repository, type TestResult } from "@/api/destinations";
import EmptyState from "@/components/EmptyState.vue";
import DestinationForm from "@/components/destinations/DestinationForm.vue";
import TestSteps from "@/components/destinations/TestSteps.vue";
import { secondDestinationApi } from "@/lib/secondDestination";
import TypedNameDialog from "@/components/nodes/TypedNameDialog.vue";
import StepUpDialog from "@/components/StepUpDialog.vue";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiBadge from "@/components/ui/UiBadge.vue";
import UiButton from "@/components/ui/UiButton.vue";
import { useLocale } from "@/i18n";
import { almostFull, destinationErrorKey } from "@/lib/destinations";
import { formatBytes, formatDateTime } from "@/lib/format";
import { useAuthStore } from "@/stores/auth";
import RepositoryMaintenance from "@/components/maintenance/RepositoryMaintenance.vue";

/** Destinations page: list, connection test, space, repositories; admins add, edit, disable and
 * delete (step-up for each change, typed name for delete), and remove a disabled destination
 * from the catalog with its copies (owner decisions of 15 and 17 Dec: typed name and step-up; a
 * failing destination shows a hint to disable it first). Observers see everything but forms. */
const { t } = useI18n();
const { locale } = useLocale();
const auth = useAuthStore();

const destinations = ref<Destination[]>([]);
const loaded = ref(false);
const loadError = ref("");
const success = ref("");

async function load() {
  try {
    destinations.value = await destinationsApi.list();
    loaded.value = true;
    loadError.value = "";
  } catch (err) {
    loadError.value = t(destinationErrorKey(err));
  }
}
onMounted(load);

const statusTone = { ok: "success", failing: "danger", disabled: "neutral" } as const;
const statusIcon = { ok: CircleCheck, failing: CircleX, disabled: CircleOff } as const;

function spaceText(d: Destination): string {
  if (d.space_free !== null) {
    const free = formatBytes(d.space_free, locale.value);
    return d.space_total !== null
      ? t("destinations.space.freeOf", { free, total: formatBytes(d.space_total, locale.value) })
      : t("destinations.space.free", { free });
  }
  return d.space_at ? t("destinations.space.notReported") : t("destinations.space.unknown");
}

function lastTestText(d: Destination): string {
  if (!d.last_test_at) return t("destinations.lastTest.never");
  const time = formatDateTime(d.last_test_at, locale.value);
  return d.last_test_result?.ok ? t("destinations.lastTest.ok", { time }) : t("destinations.lastTest.failed", { time });
}

// Test a saved destination
const tests = reactive<Record<string, { busy: boolean; result?: TestResult; error?: string }>>({});
async function test(d: Destination) {
  tests[d.id] = { busy: true };
  try {
    tests[d.id] = { busy: false, result: await destinationsApi.test(d.id) };
  } catch (err) {
    tests[d.id] = { busy: false, error: t(destinationErrorKey(err)) };
  }
  void load();
}

// Repositories per destination
const repos = reactive<Record<string, { open: boolean; items?: Repository[]; error?: string }>>({});
async function toggleRepos(d: Destination) {
  const current = repos[d.id];
  if (current?.open) {
    current.open = false;
    return;
  }
  repos[d.id] = { open: true };
  try {
    repos[d.id]!.items = await destinationsApi.repositories({ destination_id: d.id });
  } catch (err) {
    repos[d.id]!.error = t(destinationErrorKey(err));
  }
}
const repoTone = { ready: "success", missing: "warning", password_mismatch: "danger", unreachable: "danger", check_failed: "danger" } as const;

// Add / edit
const formOpen = ref(false);
const editing = ref<Destination | null>(null);
function openForm(d: Destination | null = null) {
  success.value = "";
  editing.value = d;
  formOpen.value = true;
}
async function onSaved(message: string) {
  success.value = message;
  await load();
}

// Enable / disable and delete: step-up
const stepUp = reactive({
  open: false,
  summary: "",
  confirmLabel: "",
  danger: false,
  action: async (_code: string): Promise<void> => {},
  after: (): void => {},
});
const actionError = ref("");

function guarded(fn: (code: string) => Promise<void>) {
  return async (code: string) => {
    actionError.value = "";
    try {
      await fn(code);
    } catch (err) {
      if (err instanceof Error && err.name === "StepUpError") throw err;
      actionError.value = t(destinationErrorKey(err));
      stepUp.after = () => {};
    }
  };
}

function toggle(d: Destination) {
  success.value = "";
  const enable = !d.enabled;
  Object.assign(stepUp, {
    open: true,
    danger: !enable,
    confirmLabel: enable ? t("destinations.actions.enable") : t("destinations.actions.disable"),
    summary: enable
      ? t("destinations.toggle.enableSummary", { name: d.name })
      : t("destinations.toggle.disableSummary", { name: d.name }),
    after: () => {
      success.value = enable
        ? t("destinations.toggle.enabled", { name: d.name })
        : t("destinations.toggle.disabled", { name: d.name });
    },
  });
  stepUp.action = guarded(async (code) => {
    await destinationsApi.update(d.id, { enabled: enable }, code);
  });
}

const deleting = ref<Destination | null>(null);
const deleteOpen = ref(false);
function askDelete(d: Destination) {
  success.value = "";
  deleting.value = d;
  deleteOpen.value = true;
}
function onDeleteTyped(typed: string) {
  const d = deleting.value;
  if (!d) return;
  Object.assign(stepUp, {
    open: true,
    danger: true,
    confirmLabel: t("destinations.actions.delete"),
    summary: t("destinations.delete.summary", { name: d.name }),
    after: () => {
      success.value = t("destinations.delete.done", { name: d.name });
    },
  });
  stepUp.action = guarded(async (code) => {
    await destinationsApi.remove(d.id, typed, code);
  });
}

// Remove from the catalog: only offered while the destination is disabled (the central refuses
// it otherwise). A failing one must be disabled by hand first: a hint says so.
const forgetting = ref<Destination | null>(null);
const forgetOpen = ref(false);
function canForget(d: Destination): boolean {
  return !d.enabled;
}
function disableFirst(d: Destination): boolean {
  return d.enabled && d.status === "failing";
}
function askForget(d: Destination) {
  success.value = "";
  forgetting.value = d;
  forgetOpen.value = true;
}
function onForgetTyped(typed: string) {
  const d = forgetting.value;
  if (!d) return;
  let copies = 0;
  Object.assign(stepUp, {
    open: true,
    danger: true,
    confirmLabel: t("destinations.actions.forget"),
    summary: t("destinations.forget.summary", { name: d.name }),
    after: () => {
      success.value = t("destinations.forget.done", { name: d.name, copies });
    },
  });
  stepUp.action = guarded(async (code) => {
    copies = (await destinationsApi.forget(d.id, typed, code)).copies;
  });
}

// A lost destination (failing or disabled): the stacks that have it as main go to their second.
const replacing = ref<Destination | null>(null);
const replaceOpen = ref(false);
function askReplace(d: Destination) {
  success.value = "";
  replacing.value = d;
  replaceOpen.value = true;
}
function onReplaceTyped(typed: string) {
  const d = replacing.value;
  if (!d) return;
  let done = "";
  Object.assign(stepUp, {
    open: true,
    danger: true,
    confirmLabel: t("secondDestination.all.button"),
    summary: t("secondDestination.all.summary", { name: d.name }),
    after: () => {
      success.value = done;
    },
  });
  stepUp.action = guarded(async (code) => {
    const out = await secondDestinationApi.promoteAll(d.id, typed, code);
    done = t("secondDestination.all.done", { n: out.promoted });
    if (out.left.length) done += " " + t("secondDestination.all.left", { name: d.name, stacks: out.left.map((s) => s.name).join(", ") });
  });
}

async function onStepUpDone() {
  stepUp.after();
  await load();
}
</script>

<template>
  <section class="space-y-5" aria-labelledby="destinations-title">
    <div class="flex flex-wrap items-start justify-between gap-3">
      <div>
        <h1 id="destinations-title" class="flex items-center gap-2 text-2xl font-semibold">
          <HardDrive class="size-6 text-muted-foreground" aria-hidden="true" />
          {{ t("destinations.title") }}
        </h1>
        <p class="mt-1 max-w-3xl text-sm text-muted-foreground">{{ t("destinations.intro") }}</p>
        <p v-if="!auth.isAdmin" class="mt-1 text-sm text-muted-foreground">{{ t("destinations.readOnly") }}</p>
      </div>
      <UiButton v-if="auth.isAdmin" data-testid="destination-add" @click="openForm()">
        <Plus class="size-4" aria-hidden="true" />
        {{ t("destinations.add") }}
      </UiButton>
    </div>

    <UiAlert v-if="success" variant="success" data-testid="destination-success">{{ success }}</UiAlert>
    <UiAlert v-if="actionError" variant="error" data-testid="destination-error">{{ actionError }}</UiAlert>
    <UiAlert v-if="loadError" variant="error">
      <p>{{ loadError }}</p>
      <UiButton class="mt-3" variant="secondary" size="sm" data-testid="destinations-retry" @click="load">{{ t("common.retry") }}</UiButton>
    </UiAlert>
    <p v-if="!loaded && !loadError" role="status" class="text-sm text-muted-foreground">{{ t("common.loading") }}</p>
    <EmptyState v-else-if="loaded && destinations.length === 0" name="no-destinations">
      <p class="text-sm text-muted-foreground" data-testid="destinations-empty">
        {{ t("destinations.empty") }}
      </p>
    </EmptyState>

    <ul v-else class="space-y-3">
      <li
        v-for="d in destinations"
        :key="d.id"
        class="space-y-3 rounded-xl border border-border bg-card p-4"
        :data-testid="`destination-${d.name}`"
      >
        <div class="flex flex-wrap items-start justify-between gap-3">
          <div class="min-w-0 space-y-1 text-sm">
            <p class="flex flex-wrap items-center gap-2">
              <span class="text-base font-medium">{{ d.name }}</span>
              <UiBadge :tone="statusTone[d.status]" :icon="statusIcon[d.status]" data-testid="destination-status">
                {{ t(`destinations.status.${d.status}`) }}
              </UiBadge>
              <UiBadge v-for="w in d.warnings" :key="w" tone="warning" :icon="TriangleAlert" data-testid="destination-warning">
                {{ t(`destinations.warnings.${w}`) }}
              </UiBadge>
              <UiBadge v-if="almostFull(d)" tone="warning" :icon="TriangleAlert">{{ t("destinations.space.almostFull") }}</UiBadge>
            </p>
            <dl class="grid grid-cols-[auto_1fr] gap-x-3 gap-y-0.5">
              <dt class="text-muted-foreground">{{ t("destinations.columns.kind") }}</dt>
              <dd>{{ t(`destinations.kinds.${d.kind}`) }}</dd>
              <dt class="text-muted-foreground">{{ t("destinations.columns.root") }}</dt>
              <dd class="font-mono text-xs break-all">{{ d.root }}</dd>
              <dt class="text-muted-foreground">{{ t("destinations.columns.space") }}</dt>
              <dd data-testid="destination-space">
                {{ spaceText(d) }}
                <span v-if="d.space_used !== null" class="text-muted-foreground" data-testid="destination-used">
                  · {{ t("destinations.space.used", { used: formatBytes(d.space_used, locale) }) }}
                </span>
              </dd>
              <dt class="text-muted-foreground">{{ t("destinations.columns.repositories") }}</dt>
              <dd data-testid="destination-repos">{{ d.repository_count }}</dd>
              <dt class="text-muted-foreground">{{ t("destinations.columns.lastTest") }}</dt>
              <dd data-testid="destination-last-test">{{ lastTestText(d) }}</dd>
            </dl>
            <p class="text-xs text-muted-foreground" data-testid="destination-process">{{ t(`destinations.process.${d.process}`) }}</p>
            <p v-if="d.last_error" class="font-mono text-xs break-all text-danger">{{ d.last_error }}</p>
            <p v-if="auth.isAdmin && disableFirst(d)" class="max-w-prose text-xs text-muted-foreground" :data-testid="`destination-forget-hint-${d.name}`">
              {{ t("destinations.forget.disableFirst") }}
            </p>
          </div>
          <div class="flex flex-wrap gap-1.5">
            <template v-if="auth.isAdmin">
              <UiButton variant="secondary" size="sm" :loading="tests[d.id]?.busy" :data-testid="`destination-test-${d.name}`" @click="test(d)">
                <Cable class="size-4" aria-hidden="true" />
                {{ t("destinations.actions.test") }}
              </UiButton>
              <UiButton variant="secondary" size="sm" :data-testid="`destination-edit-${d.name}`" @click="openForm(d)">
                <Pencil class="size-4" aria-hidden="true" />
                {{ t("destinations.actions.edit") }}
              </UiButton>
              <UiButton variant="secondary" size="sm" :data-testid="`destination-toggle-${d.name}`" @click="toggle(d)">
                <Power class="size-4" aria-hidden="true" />
                {{ d.enabled ? t("destinations.actions.disable") : t("destinations.actions.enable") }}
              </UiButton>
              <UiButton variant="secondary" size="sm" :data-testid="`destination-delete-${d.name}`" @click="askDelete(d)">
                <Trash2 class="size-4" aria-hidden="true" />
                {{ t("destinations.actions.delete") }}
              </UiButton>
              <UiButton
                v-if="!d.enabled || d.status === 'failing'"
                variant="secondary"
                size="sm"
                :data-testid="`destination-replace-${d.name}`"
                @click="askReplace(d)"
              >
                <Replace class="size-4" aria-hidden="true" />
                {{ t("secondDestination.all.button") }}
              </UiButton>
              <UiButton
                v-if="canForget(d)"
                variant="secondary"
                size="sm"
                :data-testid="`destination-forget-${d.name}`"
                @click="askForget(d)"
              >
                <ArchiveX class="size-4" aria-hidden="true" />
                {{ t("destinations.actions.forget") }}
              </UiButton>
            </template>
            <UiButton
              variant="secondary"
              size="sm"
              :aria-expanded="Boolean(repos[d.id]?.open)"
              :data-testid="`destination-repos-${d.name}`"
              @click="toggleRepos(d)"
            >
              <component :is="repos[d.id]?.open ? ChevronDown : ChevronRight" class="size-4" aria-hidden="true" />
              {{ repos[d.id]?.open ? t("destinations.actions.hideRepositories") : t("destinations.actions.repositories") }}
            </UiButton>
          </div>
        </div>

        <p v-if="tests[d.id]?.busy" role="status" class="text-sm text-muted-foreground">{{ t("destinations.test.running") }}</p>
        <TestSteps v-else-if="tests[d.id]?.result" :result="tests[d.id]!.result!" />
        <UiAlert v-else-if="tests[d.id]?.error" variant="error">{{ tests[d.id]!.error }}</UiAlert>

        <div v-if="repos[d.id]?.open" class="space-y-2" :data-testid="`repositories-${d.name}`">
          <h2 class="text-sm font-semibold">{{ t("destinations.repositories.title", { name: d.name }) }}</h2>
          <UiAlert v-if="repos[d.id]!.error" variant="error">{{ repos[d.id]!.error }}</UiAlert>
          <p v-else-if="!repos[d.id]!.items" role="status" class="text-sm text-muted-foreground">{{ t("common.loading") }}</p>
          <p v-else-if="repos[d.id]!.items!.length === 0" class="text-sm text-muted-foreground">
            {{ t("destinations.repositories.empty") }}
          </p>
          <div v-else class="overflow-x-auto">
            <table class="w-full text-left text-sm">
              <thead class="text-muted-foreground">
                <tr>
                  <th class="py-1 pr-3 font-medium">{{ t("destinations.repositories.stack") }}</th>
                  <th class="py-1 pr-3 font-medium">{{ t("destinations.repositories.node") }}</th>
                  <th class="py-1 pr-3 font-medium">{{ t("destinations.repositories.path") }}</th>
                  <th class="py-1 pr-3 font-medium">{{ t("destinations.repositories.status") }}</th>
                  <th class="py-1 font-medium">{{ t("destinations.repositories.lastCheck") }}</th>
                </tr>
              </thead>
              <tbody class="divide-y divide-border">
                <tr v-for="r in repos[d.id]!.items" :key="r.id" :data-testid="`repository-${r.stack_name}`">
                  <td class="py-1 pr-3">
                    <RouterLink :to="`/stacks/${r.stack_id}`" class="underline-offset-2 hover:underline">{{ r.stack_name }}</RouterLink>
                  </td>
                  <td class="py-1 pr-3">{{ r.node_name ?? "" }}</td>
                  <td class="py-1 pr-3 font-mono text-xs break-all">{{ r.path }}</td>
                  <td class="py-1 pr-3">
                    <UiBadge :tone="repoTone[r.status]">{{ t(`destinations.repositories.statuses.${r.status}`) }}</UiBadge>
                  </td>
                  <td class="py-1">{{ r.last_check_at ? formatDateTime(r.last_check_at, locale) : t("destinations.repositories.never") }}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>
      </li>
    </ul>

    <DestinationForm v-if="auth.isAdmin" v-model:open="formOpen" :destination="editing" @saved="onSaved" />

    <TypedNameDialog
      v-model:open="deleteOpen"
      :name="deleting?.name ?? ''"
      :title="t('destinations.delete.title', { name: deleting?.name ?? '' })"
      :description="t('destinations.delete.intro')"
      :typed-label="t('destinations.delete.label', { name: deleting?.name ?? '' })"
      :mismatch-text="t('destinations.delete.mismatch', { name: deleting?.name ?? '' })"
      :confirm-label="t('common.continue')"
      @confirm="onDeleteTyped"
    />

    <TypedNameDialog
      v-model:open="forgetOpen"
      :name="forgetting?.name ?? ''"
      :title="t('destinations.forget.title', { name: forgetting?.name ?? '' })"
      :description="t('destinations.forget.intro', { n: forgetting?.repository_count ?? 0 })"
      :typed-label="t('destinations.forget.label', { name: forgetting?.name ?? '' })"
      :mismatch-text="t('destinations.forget.mismatch', { name: forgetting?.name ?? '' })"
      :confirm-label="t('common.continue')"
      @confirm="onForgetTyped"
    />

    <TypedNameDialog
      v-model:open="replaceOpen"
      :name="replacing?.name ?? ''"
      :title="t('secondDestination.all.title', { name: replacing?.name ?? '' })"
      :description="t('secondDestination.all.intro', { name: replacing?.name ?? '' })"
      :typed-label="t('secondDestination.all.label', { name: replacing?.name ?? '' })"
      :mismatch-text="t('secondDestination.all.mismatch', { name: replacing?.name ?? '' })"
      :confirm-label="t('common.continue')"
      @confirm="onReplaceTyped"
    />

    <StepUpDialog
      v-model:open="stepUp.open"
      :summary="stepUp.summary"
      :action="stepUp.action"
      :confirm-label="stepUp.confirmLabel"
      :danger="stepUp.danger"
      @done="onStepUpDone"
    />

    <RepositoryMaintenance :admin="auth.isAdmin" />
  </section>
</template>
