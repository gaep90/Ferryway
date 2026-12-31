<script setup lang="ts">
// Step 1 of a migration (`/stacks/:id/migrate`, administrators): choose the arrival node.
// Choosing a node creates the migration on the central, which only runs the checks.
import { Database, Server } from "@lucide/vue";
import { computed, ref } from "vue";
import { useI18n } from "vue-i18n";
import { useRoute, useRouter } from "vue-router";
import { stacksApi } from "@/api/endpoints";
import type { StackDetail } from "@/api/types";
import BrandIllustration from "@/components/BrandIllustration.vue";
import MigrationSteps from "@/components/migration/MigrationSteps.vue";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiBadge from "@/components/ui/UiBadge.vue";
import UiButton from "@/components/ui/UiButton.vue";
import { errorKey } from "@/lib/errors";
import { IMAGES_FROM, type ImagesFrom, migrationsApi, type MigrationTarget, type MigrationTargets, TARGET_ROUTES } from "@/lib/migrations";
import { hasDatabase } from "@/lib/stacks";

const { t, te } = useI18n();
const route = useRoute();
const router = useRouter();
const stackId = computed(() => String(route.params.id));
const stack = ref<StackDetail | null>(null);
const answer = ref<MigrationTargets | null>(null);
const chosen = ref("");
const imagesFrom = ref<ImagesFrom>("old_node");
const error = ref("");
const busy = ref(false);

async function load() {
  try {
    stack.value = await stacksApi.get(stackId.value);
    answer.value = await migrationsApi.targets(stackId.value);
  } catch (err) {
    error.value = t(errorKey(err, "migration"));
  }
}
void load();

const targets = computed(() => answer.value?.targets ?? []);
const anyEligible = computed(() => targets.value.some((x) => x.eligible));
const notMigratable = computed(() => {
  const m = answer.value?.migratable;
  if (!m || m.ok || m.reason === "migration_open") return "";
  const key = `migration.notMigratable.${m.reason}`;
  return te(key) ? t(key) : t("migration.notMigratable.other", { reason: m.reason ?? "" });
});
function reasonText(n: MigrationTarget): string {
  const code = n.reason ?? "";
  const key = `migration.target.reasons.${code}`;
  return te(key) ? t(key, { architecture: n.architecture ?? "" }) : t("migration.target.reasons.other", { reason: code });
}

const knownRoute = (n: MigrationTarget): boolean => (TARGET_ROUTES as readonly string[]).includes(n.route ?? "");

async function submit() {
  if (!chosen.value) return;
  busy.value = true;
  error.value = "";
  try {
    const { migration_id } = await migrationsApi.create(stackId.value, chosen.value, imagesFrom.value);
    await router.push({ name: "migration", params: { id: migration_id } });
  } catch (err) {
    error.value = t(errorKey(err, "migration"));
    // A migration opened meanwhile (another browser) is shown instead of the cards.
    stack.value = await stacksApi.get(stackId.value).catch(() => stack.value);
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <section class="mx-auto max-w-4xl space-y-6">
    <header class="flex items-center gap-6">
      <div class="min-w-0 flex-1 space-y-2">
        <h1 class="text-2xl font-semibold break-all" data-testid="migration-target-title">{{ t("migration.pageTitle", { stack: stack?.name ?? "" }) }}</h1>
        <MigrationSteps :step="1" />
      </div>
      <BrandIllustration name="migration" class="hidden w-40 shrink-0 md:block" />
    </header>
    <UiAlert v-if="error" variant="error" data-testid="migration-target-error">{{ error }}</UiAlert>
    <p v-if="!stack && !error" role="status" class="text-sm text-muted-foreground">{{ t("common.loading") }}</p>

    <template v-if="stack">
      <p class="flex flex-wrap items-center gap-2 text-sm">
        <Server class="size-4 text-muted-foreground" aria-hidden="true" />
        {{ t("migration.target.stack", { stack: stack.name, node: stack.node_name ?? "" }) }}
        <UiBadge v-if="hasDatabase(stack)" tone="info" :icon="Database">{{ t("stacks.badges.database") }}</UiBadge>
      </p>

      <UiAlert v-if="stack.migration" variant="info" data-testid="migration-target-open">
        {{ t("migration.target.alreadyOpen") }}
        <RouterLink :to="{ name: 'migration', params: { id: stack.migration.id } }" class="font-medium text-primary hover:underline">{{ t("migration.open") }}</RouterLink>
      </UiAlert>
      <UiAlert v-else-if="notMigratable" variant="warning" data-testid="migration-target-not-migratable">{{ notMigratable }}</UiAlert>

      <section v-else-if="answer" class="space-y-3" data-testid="migration-targets">
        <div class="space-y-2 rounded-xl border border-border bg-card p-4 text-sm" data-testid="migration-how">
          <h2 class="text-base font-semibold">{{ t("migration.target.how.title") }}</h2>
          <ol class="list-decimal space-y-1 pl-5">
            <li v-for="part in ['target', 'checks', 'precopy', 'switch', 'confirm']" :key="part">{{ t(`migration.target.how.${part}`) }}</li>
          </ol>
        </div>
        <p class="text-sm">{{ t("migration.target.intro", { stack: stack.name }) }}</p>
        <UiAlert v-if="!anyEligible" variant="warning" data-testid="migration-target-none">
          {{ answer.targets.length ? t("migration.target.none") : t("migration.target.noOther") }}
          <RouterLink :to="{ name: 'nodes' }" class="font-medium text-primary hover:underline">{{ t("migration.target.nodesLink") }}</RouterLink>
        </UiAlert>
        <fieldset class="space-y-2">
          <legend class="sr-only">{{ t("migration.wizard.target") }}</legend>
          <label
            v-for="n in targets"
            :key="n.node_id"
            :class="['flex min-h-11 items-start gap-3 rounded-lg border border-border p-3 text-sm', n.eligible ? 'cursor-pointer bg-card has-checked:border-primary' : '']"
            :data-testid="`target-card-${n.name}`"
          >
            <input v-model="chosen" class="mt-1" type="radio" name="target" :value="n.node_id" :disabled="!n.eligible" :data-testid="`target-${n.name}`" />
            <span class="min-w-0 space-y-1">
              <span class="flex flex-wrap items-center gap-2">
                <span :class="['font-medium break-all', n.eligible ? '' : 'text-muted-foreground']">{{ n.name }}</span>
                <UiBadge v-if="n.portainer" tone="info">{{ t("migration.target.portainer", { environment: n.portainer.environment_name ?? "" }) }}</UiBadge>
                <UiBadge v-if="n.architecture">{{ n.architecture }}</UiBadge>
                <UiBadge :tone="n.connected ? 'success' : 'neutral'">{{ n.connected ? t("migration.target.connected") : t("migration.target.notConnected") }}</UiBadge>
                <span v-if="n.agent_version" class="text-xs text-muted-foreground">{{ t("migration.target.agent", { version: n.agent_version }) }}</span>
              </span>
              <span v-if="!n.eligible" class="block text-warning-ink" :data-testid="`target-reason-${n.name}`">{{ reasonText(n) }}</span>
              <span v-else-if="knownRoute(n)" class="block text-muted-foreground" :data-testid="`target-route-${n.name}`">{{ t(`migration.target.routes.${n.route}`) }}</span>
            </span>
          </label>
        </fieldset>
        <fieldset v-if="anyEligible" class="space-y-2 text-sm">
          <legend class="font-medium">{{ t("migration.target.images.title") }}</legend>
          <label v-for="from in IMAGES_FROM" :key="from" class="flex min-h-11 cursor-pointer items-start gap-3">
            <input v-model="imagesFrom" class="mt-1" type="radio" name="images-from" :value="from" :data-testid="`images-from-${from}`" />
            <span class="min-w-0">
              {{ t(`migration.target.images.${from}`) }}
              <span class="block text-muted-foreground">{{ t(`migration.target.images.${from}Hint`) }}</span>
            </span>
          </label>
        </fieldset>
        <UiButton :disabled="!chosen" :loading="busy" class="w-full sm:w-auto" data-testid="migration-target-submit" @click="submit">
          {{ t("migration.target.submit") }}
        </UiButton>
      </section>
    </template>
  </section>
</template>
