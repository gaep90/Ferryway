<script setup lang="ts">
// The Migration page of the menu (every role): open migrations first, then past ones; for
// administrators the stacks that can be migrated, each with its way in.
import { ArrowRightLeft } from "@lucide/vue";
import { computed, ref, watch } from "vue";
import { useI18n } from "vue-i18n";
import { stacksApi } from "@/api/endpoints";
import type { StackSummary } from "@/api/types";
import BrandIllustration from "@/components/BrandIllustration.vue";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiBadge from "@/components/ui/UiBadge.vue";
import UiButton from "@/components/ui/UiButton.vue";
import { useLocale } from "@/i18n";
import { formatDateTime } from "@/lib/format";
import { isOpen, migrationsApi, stateTone, waitingLong, type MigrationSummary } from "@/lib/migrations";
import { usePolling } from "@/lib/polling";
import { useAuthStore } from "@/stores/auth";

const { t } = useI18n();
const { locale } = useLocale();
const auth = useAuthStore();
const first = ref<MigrationSummary[] | null>(null);
/** Older pages the user asked for ("Show older migrations"); polling refreshes the first page. */
const older = ref<MigrationSummary[]>([]);
const nextCursor = ref<string | null>(null);
const stacks = ref<StackSummary[]>([]);
const error = ref(false);

const { refresh } = usePolling(async ({ background }) => {
  try {
    const page = await migrationsApi.list({}, { background });
    first.value = page.items;
    if (!older.value.length) nextCursor.value = page.next_cursor;
    if (auth.isAdmin) stacks.value = await stacksApi.list({}, { background });
    error.value = false;
  } catch {
    error.value = true;
  }
}, 10_000);

// The stacks to migrate are for administrators: load them as soon as the role is known.
watch(
  () => auth.isAdmin,
  (admin) => {
    if (admin) void refresh();
  },
);

async function more() {
  if (!nextCursor.value) return;
  try {
    const page = await migrationsApi.list({ cursor: nextCursor.value });
    older.value = [...older.value, ...page.items];
    nextCursor.value = page.next_cursor;
  } catch {
    error.value = true;
  }
}

const migrations = computed<MigrationSummary[] | null>(() => {
  if (first.value === null) return null;
  const seen = new Set(first.value.map((m) => m.id));
  return [...first.value, ...older.value.filter((m) => !seen.has(m.id))];
});
const open = computed(() => (migrations.value ?? []).filter((m) => isOpen(m.state)));
const past = computed(() => (migrations.value ?? []).filter((m) => !isOpen(m.state)));
const openByStack = computed(() => new Map(open.value.map((m) => [m.stack_id, m])));
const sorted = computed(() => [...stacks.value].sort((a, b) => a.name.localeCompare(b.name)));
const route = (m: MigrationSummary) => t("overview.migrations.route", { from: m.from_node_name ?? "", to: m.to_node_name ?? "" });
const when = (v: string | null) => formatDateTime(v, locale.value);
</script>

<template>
  <section class="space-y-6">
    <header class="flex items-center gap-6">
      <div class="min-w-0 flex-1 space-y-1">
        <h1 class="flex items-center gap-2 text-2xl font-semibold"><ArrowRightLeft class="size-6" aria-hidden="true" />{{ t("migration.title") }}</h1>
        <p class="text-sm text-muted-foreground">{{ t("migration.intro") }}</p>
      </div>
      <BrandIllustration name="migration" class="hidden w-48 shrink-0 md:block" />
    </header>
    <UiAlert v-if="error" variant="error">{{ t("migration.loadError") }}</UiAlert>
    <UiAlert v-if="!auth.isAdmin" variant="info">{{ t("migration.observerNote") }}</UiAlert>
    <p v-if="migrations === null && !error" role="status" class="text-sm text-muted-foreground">{{ t("common.loading") }}</p>

    <template v-if="migrations !== null">
      <section class="space-y-2" aria-labelledby="migrations-open">
        <h2 id="migrations-open" class="text-lg font-semibold">{{ t("migration.list.open") }}</h2>
        <p v-if="!open.length" class="text-sm text-muted-foreground" data-testid="migrations-no-open">{{ t("migration.list.noOpen") }}</p>
        <ul v-else class="divide-y divide-border rounded-lg border border-border" data-testid="migrations-open">
          <li v-for="m in open" :key="m.id" class="flex flex-wrap items-center gap-x-3 gap-y-1 px-3 py-2 text-sm" :data-testid="`migration-row-${m.id}`">
            <RouterLink :to="{ name: 'migration', params: { id: m.id } }" class="font-medium text-primary break-all hover:underline">{{ m.stack_name }}</RouterLink>
            <span class="text-muted-foreground">{{ route(m) }}</span>
            <UiBadge :tone="stateTone(m.state, m.failure_reason)">{{ t(`migration.states.${m.state}`) }}</UiBadge>
            <UiBadge v-if="waitingLong(m)" tone="warning" :data-testid="`migration-days-${m.id}`">{{ t("migration.list.days", { days: m.waiting_days ?? 0 }) }}</UiBadge>
            <span class="text-muted-foreground">{{ when(m.switched_at ?? m.updated_at) }}</span>
          </li>
        </ul>
      </section>

      <section class="space-y-2" aria-labelledby="migrations-past">
        <h2 id="migrations-past" class="text-lg font-semibold">{{ t("migration.list.past") }}</h2>
        <p v-if="!past.length && !open.length" class="text-sm text-muted-foreground" data-testid="migrations-empty">{{ t("migration.list.empty") }}</p>
        <template v-else-if="past.length">
          <table class="hidden w-full text-left text-sm md:table" data-testid="migrations-past">
            <thead>
              <tr class="text-muted-foreground">
                <th scope="col" class="py-1">{{ t("migration.list.columns.stack") }}</th>
                <th scope="col">{{ t("migration.list.columns.route") }}</th>
                <th scope="col">{{ t("migration.list.columns.state") }}</th>
                <th scope="col">{{ t("migration.list.columns.since") }}</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="m in past" :key="m.id" class="border-t border-border">
                <td class="py-1 break-all">
                  <RouterLink :to="{ name: 'migration', params: { id: m.id } }" class="text-primary hover:underline">{{ m.stack_name }}</RouterLink>
                </td>
                <td>{{ route(m) }}</td>
                <td><UiBadge :tone="stateTone(m.state, m.failure_reason)">{{ t(`migration.states.${m.state}`) }}</UiBadge></td>
                <td>{{ when(m.updated_at) }}</td>
              </tr>
            </tbody>
          </table>
          <ul class="space-y-2 md:hidden">
            <li v-for="m in past" :key="m.id" class="rounded-lg border border-border p-3 text-sm">
              <RouterLink :to="{ name: 'migration', params: { id: m.id } }" class="font-medium text-primary break-all hover:underline">{{ m.stack_name }}</RouterLink>
              <p class="text-muted-foreground">{{ route(m) }}</p>
              <p class="flex flex-wrap items-center gap-2">
                <UiBadge :tone="stateTone(m.state, m.failure_reason)">{{ t(`migration.states.${m.state}`) }}</UiBadge>
                {{ when(m.updated_at) }}
              </p>
            </li>
          </ul>
        </template>
        <UiButton v-if="nextCursor" variant="secondary" size="sm" data-testid="migrations-more" @click="more">{{ t("migration.list.more") }}</UiButton>
      </section>

      <section v-if="auth.isAdmin" class="space-y-2" aria-labelledby="migrations-stacks">
        <h2 id="migrations-stacks" class="text-lg font-semibold">{{ t("migration.list.pickStack") }}</h2>
        <ul class="divide-y divide-border rounded-lg border border-border" data-testid="migration-stacks">
          <li v-for="s in sorted" :key="s.id" class="flex flex-wrap items-center justify-between gap-2 px-3 py-2 text-sm">
            <span class="flex min-w-0 flex-wrap items-center gap-2">
              <span class="break-all">{{ s.name }}</span>
              <span class="text-muted-foreground">{{ s.node_name }}</span>
            </span>
            <RouterLink
              v-if="openByStack.get(s.id)"
              :to="{ name: 'migration', params: { id: openByStack.get(s.id)!.id } }"
              class="text-primary hover:underline"
              >{{ t(`migration.states.${openByStack.get(s.id)!.state}`) }}</RouterLink
            >
            <RouterLink v-else-if="s.status === 'missing'" :to="{ name: 'restore-wizard', params: { id: s.id } }" class="text-warning-ink hover:underline">
              {{ t("migration.list.nodeLost") }}
            </RouterLink>
            <RouterLink v-else :to="{ name: 'migration-target', params: { id: s.id } }" class="min-h-11 content-center font-medium text-primary hover:underline sm:min-h-0" :data-testid="`migrate-${s.id}`">
              {{ t("migration.list.migrate") }}
            </RouterLink>
          </li>
        </ul>
      </section>
    </template>
  </section>
</template>
