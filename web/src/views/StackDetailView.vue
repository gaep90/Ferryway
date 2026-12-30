<script setup lang="ts">
import { ArrowLeft, Database, Server, Trash2, TriangleAlert } from "@lucide/vue";
import { computed, nextTick, ref, watch } from "vue";
import { useI18n } from "vue-i18n";
import { useRoute, useRouter } from "vue-router";
import { ApiError } from "@/api/client";
import { nodesApi, stacksApi } from "@/api/endpoints";
import type { StackComponent, StackDetail } from "@/api/types";
import BackupSettingsForm from "@/components/backup/BackupSettingsForm.vue";
import StackBackups from "@/components/backup/StackBackups.vue";
import SecondDestination from "@/components/destinations/SecondDestination.vue";
import StackDestination from "@/components/destinations/StackDestination.vue";
import StackRetention from "@/components/maintenance/StackRetention.vue";
import StackRestores from "@/components/restore/StackRestores.vue";
import StackRestoreTests from "@/components/restore/StackRestoreTests.vue";
import TypedNameDialog from "@/components/nodes/TypedNameDialog.vue";
import StackSchedules from "@/components/schedules/StackSchedules.vue";
import MigrateButton from "@/components/migration/MigrateButton.vue";
import MigrationBanner from "@/components/migration/MigrationBanner.vue";
import DatabaseSetting from "@/components/stacks/DatabaseSetting.vue";
import DefinitionPanel from "@/components/stacks/DefinitionPanel.vue";
import DriftExplanation from "@/components/stacks/DriftExplanation.vue";
import HealthLabel from "@/components/stacks/HealthLabel.vue";
import StackComponents from "@/components/stacks/StackComponents.vue";
import StackKindLabel from "@/components/stacks/StackKindLabel.vue";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiBadge from "@/components/ui/UiBadge.vue";
import UiButton from "@/components/ui/UiButton.vue";
import { errorKey } from "@/lib/errors";
import { type PollRun, usePolling } from "@/lib/polling";
import { restoresApi } from "@/lib/restores";
import { containerCounts, hasDatabase, STACKS_POLL_MS, stackHealth, stackKind } from "@/lib/stacks";
import { useAuthStore } from "@/stores/auth";

const { t } = useI18n();
const auth = useAuthStore();
const route = useRoute();
const router = useRouter();

const id = computed(() => String(route.params.id ?? ""));
const stack = ref<StackDetail | null>(null);
const nodeName = ref("");
const loadError = ref("");
const notFound = ref(false);
const refreshFailed = ref(false);

/** The hint "looks like a Portainer stack" is wrong for a stack that a migration recreated outside
 * Portainer: shown only once its last change of node is known (or cannot be read). */
const portainerHint = ref(false);
let hintAsked = "";
async function checkHint(s: StackDetail) {
  const key = `${s.id}:${s.node_id}`;
  if (!s.definition_flags?.portainer_hint || hintAsked === key) return;
  hintAsked = key;
  portainerHint.value = false;
  const answer = await restoresApi.claims(s.id, { background: true }).catch(() => null);
  // The history comes newest first.
  if (hintAsked === key) portainerHint.value = answer?.history[0]?.reason !== "migration";
}

async function load(run: PollRun = { background: false }) {
  try {
    const next = await stacksApi.get(id.value, { background: run.background });
    stack.value = next;
    void checkHint(next);
    loadError.value = "";
    refreshFailed.value = false;
    if (next.node_name) nodeName.value = next.node_name;
    else if (!nodeName.value) {
      const nodes = await nodesApi.list({ background: run.background }).catch(() => []);
      nodeName.value = nodes.find((n) => n.id === next.node_id)?.name ?? "";
    }
  } catch (err) {
    if (err instanceof ApiError && err.status === 404) {
      notFound.value = true;
      stack.value = null;
    } else if (stack.value) refreshFailed.value = true;
    else loadError.value = t(errorKey(err));
  }
}
const { refresh } = usePolling(load, STACKS_POLL_MS);

// Another stack opened from this page: start again from its own data.
watch(id, () => {
  stack.value = null;
  nodeName.value = "";
  notFound.value = false;
  tab.value = "components";
  void refresh();
});

type Tab = "components" | "backups" | "retention" | "definition" | "settings";
const tab = ref<Tab>("components");
// Observers never see the definition tab (design: observers see drift flags, not versions).
const tabs = computed<{ id: Tab; label: string }[]>(() => [
  { id: "components", label: t("stack.tabs.components") },
  { id: "backups", label: t("backup.tab") },
  { id: "retention", label: t("maintenance.tab") },
  ...(auth.isAdmin ? [{ id: "definition" as const, label: t("stack.tabs.definition") }] : []),
  { id: "settings", label: t("stack.tabs.settings") },
]);
watch(
  () => auth.isAdmin,
  (admin) => {
    if (!admin && tab.value === "definition") tab.value = "components";
  },
);

async function onTabKey(event: KeyboardEvent, index: number) {
  const delta = event.key === "ArrowRight" ? 1 : event.key === "ArrowLeft" ? -1 : 0;
  if (!delta) return;
  const next = tabs.value[(index + delta + tabs.value.length) % tabs.value.length]!;
  tab.value = next.id;
  await nextTick();
  document.getElementById(`tab-${next.id}`)?.focus();
}

function onComponentUpdated(component: StackComponent) {
  if (!stack.value) return;
  stack.value = {
    ...stack.value,
    components: stack.value.components.map((c) => (c.id === component.id ? { ...c, ...component } : c)),
  };
}

function onStackUpdated(patch: Partial<StackDetail>) {
  if (!stack.value) return;
  stack.value = { ...stack.value, ...patch, components: patch.components ?? stack.value.components };
}

// "Raise the limit" from the first-copy warning: open the backup settings.
async function raiseLimit() {
  tab.value = "settings";
  await nextTick();
  document.querySelector<HTMLInputElement>('[data-testid="backup-downtime"]')?.focus();
}

const kind = computed(() => (stack.value ? stackKind(stack.value) : "compose"));
const counts = computed(() => (stack.value ? containerCounts(stack.value, stack.value.components) : null));

// Remove a missing stack from the list (typed name).
const removeOpen = ref(false);
const removeError = ref("");

async function onRemove(typed: string) {
  if (!stack.value) return;
  removeError.value = "";
  const name = stack.value.name;
  try {
    await stacksApi.remove(stack.value.id, typed);
    await router.push({ name: "stacks", query: { removed: name } });
  } catch (err) {
    removeError.value = t(errorKey(err, "deleteStack"));
  }
}
</script>

<template>
  <section class="space-y-5">
    <RouterLink to="/stacks" class="inline-flex items-center gap-1.5 text-sm text-primary hover:underline">
      <ArrowLeft class="size-4" aria-hidden="true" />
      {{ t("stack.back") }}
    </RouterLink>

    <UiAlert v-if="notFound" variant="warning" data-testid="stack-not-found">{{ t("stack.notFound") }}</UiAlert>
    <UiAlert v-else-if="loadError" variant="error">
      <p>{{ loadError }}</p>
      <UiButton class="mt-3" variant="secondary" size="sm" @click="refresh">{{ t("common.retry") }}</UiButton>
    </UiAlert>
    <p v-else-if="!stack" role="status" class="text-sm text-muted-foreground">{{ t("common.loading") }}</p>

    <template v-else>
      <header class="space-y-2">
        <div class="flex flex-wrap items-start justify-between gap-2">
          <h1 class="text-2xl font-semibold break-all" data-testid="stack-name">{{ stack.name }}</h1>
          <MigrateButton v-if="auth.isAdmin" :stack-id="stack.id" :missing="stack.status === 'missing'" :migration-open="!!stack.migration" />
        </div>
        <div class="flex flex-wrap items-center gap-x-4 gap-y-2 text-sm text-foreground-soft">
          <StackKindLabel :kind="kind" />
          <span class="inline-flex items-center gap-1.5">
            <Server class="size-4 text-muted-foreground" aria-hidden="true" />
            {{ t("stack.onNode", { node: nodeName || t("stacks.unknownNode") }) }}
          </span>
          <span v-if="counts" data-testid="stack-counts">{{ t("stacks.running", { running: counts.running, total: counts.total }) }}</span>
          <HealthLabel :state="stackHealth(stack, stack.components)" />
          <UiBadge v-if="hasDatabase(stack)" tone="info" :icon="Database" data-testid="badge-database">{{ t("stacks.badges.database") }}</UiBadge>
          <UiBadge v-if="stack.status === 'missing'" tone="danger" :icon="TriangleAlert" data-testid="badge-missing">
            {{ t("stacks.badges.missing") }}
          </UiBadge>
        </div>
      </header>

      <MigrationBanner v-if="stack.migration" :migration="stack.migration" />

      <UiAlert v-if="refreshFailed" variant="warning">
        {{ t("stack.stale") }}
      </UiAlert>

      <UiAlert v-if="stack.status === 'missing'" variant="warning" :title="t('stack.missingTitle')" data-testid="stack-missing">
        <p>{{ t("stack.missingText") }}</p>
        <UiButton v-if="auth.isAdmin" class="mt-3" variant="secondary" size="sm" data-testid="stack-remove" @click="removeOpen = true">
          <Trash2 class="size-4" aria-hidden="true" />
          {{ t("stack.remove") }}
        </UiButton>
      </UiAlert>
      <UiAlert v-if="removeError" variant="error">{{ removeError }}</UiAlert>

      <DriftExplanation :stack="stack" :portainer-hint="portainerHint" />

      <div>
        <div role="tablist" :aria-label="t('stack.tabs.label')" class="flex gap-1 overflow-x-auto overflow-y-hidden border-b border-border">
          <button
            v-for="(tb, i) in tabs"
            :id="`tab-${tb.id}`"
            :key="tb.id"
            type="button"
            role="tab"
            :aria-selected="tab === tb.id"
            :aria-controls="`panel-${tb.id}`"
            :tabindex="tab === tb.id ? 0 : -1"
            :data-testid="`tab-${tb.id}`"
            :class="[
              'shrink-0 border-b-2 px-3 py-2 text-sm font-medium whitespace-nowrap focus-visible:-outline-offset-2',
              tab === tb.id
                ? 'border-primary text-primary-ink'
                : 'border-transparent text-muted-foreground hover:text-foreground',
            ]"
            @click="tab = tb.id"
            @keydown="onTabKey($event, i)"
          >
            {{ tb.label }}
          </button>
        </div>
        <div :id="`panel-${tab}`" role="tabpanel" :aria-labelledby="`tab-${tab}`" class="pt-5">
          <StackComponents v-if="tab === 'components'" :stack="stack" :admin="auth.isAdmin" @updated="onComponentUpdated" />
          <DefinitionPanel v-else-if="tab === 'definition' && auth.isAdmin" :stack="stack" @refresh="refresh" />
          <div v-else-if="tab === 'backups'" class="space-y-5">
            <StackBackups :stack="stack" :admin="auth.isAdmin" @raise-limit="raiseLimit" />
            <StackRestoreTests :stack-id="stack.id" :admin="auth.isAdmin" />
            <StackRestores :stack-id="stack.id" :admin="auth.isAdmin" />
            <StackSchedules :stack-id="stack.id" />
          </div>
          <StackRetention v-else-if="tab === 'retention'" :stack-id="stack.id" :stack-name="stack.name" :admin="auth.isAdmin" />
          <div v-else-if="tab === 'settings'" class="space-y-5">
            <DatabaseSetting :stack="stack" :admin="auth.isAdmin" @updated="onStackUpdated" />
            <BackupSettingsForm :stack="stack" :admin="auth.isAdmin" @updated="onStackUpdated" />
            <StackDestination :stack-id="stack.id" :admin="auth.isAdmin" :stack-name="stack.name" />
            <SecondDestination :stack-id="stack.id" :admin="auth.isAdmin" :stack-name="stack.name" />
          </div>
        </div>
      </div>

      <TypedNameDialog
        v-model:open="removeOpen"
        :name="stack.name"
        :title="t('stack.removeTitle', { name: stack.name })"
        :description="t('stack.removeIntro')"
        :typed-label="t('stack.removeLabel', { name: stack.name })"
        :mismatch-text="t('stack.removeMismatch', { name: stack.name })"
        :confirm-label="t('stack.remove')"
        @confirm="onRemove"
      />
    </template>
  </section>
</template>
