<script setup lang="ts">
// The Restore page of the menu: the restores (every role) and, for administrators, the stacks
// to restore, those on a lost node included (a full restore exists for them).
import { History } from "@lucide/vue";
import { computed, ref } from "vue";
import { useI18n } from "vue-i18n";
import { request } from "@/api/client";
import type { StackSummary } from "@/api/types";
import BrandIllustration from "@/components/BrandIllustration.vue";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiBadge from "@/components/ui/UiBadge.vue";
import { formatDateTime } from "@/lib/format";
import { usePolling } from "@/lib/polling";
import { restoresApi, type RestoreSummary } from "@/lib/restores";
import { useAuthStore } from "@/stores/auth";

const { t, locale } = useI18n();
const auth = useAuthStore();
const restores = ref<RestoreSummary[]>([]);
const stacks = ref<StackSummary[]>([]);
const error = ref(false);

usePolling(async ({ background }) => {
  try {
    restores.value = await restoresApi.list(undefined, { background });
    if (auth.isAdmin) stacks.value = await request<StackSummary[]>("GET", "/stacks", { background });
    error.value = false;
  } catch {
    error.value = true;
  }
}, 10_000);

const sorted = computed(() => [...stacks.value].sort((a, b) => a.name.localeCompare(b.name)));
const state = (r: RestoreSummary) => r.run_state ?? r.state;
const tone = (s: string) =>
  s === "succeeded" ? "success" : s === "failed" ? "danger" : s === "running" || s === "checking" ? "info" : "neutral";
</script>

<template>
  <section class="space-y-6">
    <header class="space-y-1">
      <h1 class="flex items-center gap-2 text-2xl font-semibold"><History class="size-6" aria-hidden="true" />{{ t("restore.title") }}</h1>
      <p class="text-sm text-muted-foreground">{{ t("restore.intro") }}</p>
    </header>
    <UiAlert v-if="error" variant="error">{{ t("restore.loadError") }}</UiAlert>
    <!-- Observers cannot restore: the access-denied picture beside the note, not on phones. -->
    <div v-if="!auth.isAdmin" class="flex items-center gap-4">
      <BrandIllustration name="access-denied" class="hidden w-40 shrink-0 sm:block" />
      <UiAlert variant="info" class="flex-1">{{ t("restore.observerNote") }}</UiAlert>
    </div>

    <section v-if="auth.isAdmin" class="space-y-2">
      <h2 class="text-lg font-semibold">{{ t("restore.pickStack") }}</h2>
      <ul class="divide-y divide-border rounded-lg border border-border" data-testid="restore-stacks">
        <li v-for="s in sorted" :key="s.id" class="flex items-center justify-between gap-2 px-3 py-2 text-sm">
          <span class="flex items-center gap-2">
            {{ s.name }} <span class="text-muted-foreground">{{ s.node_name }}</span>
            <UiBadge v-if="s.status === 'missing'" tone="warning">{{ t("restore.nodeLost") }}</UiBadge>
          </span>
          <RouterLink :to="`/stacks/${s.id}/restore`" class="font-medium text-primary hover:underline">
            {{ t("restore.restoreStack") }}
          </RouterLink>
        </li>
      </ul>
    </section>

    <section class="space-y-2">
      <h2 class="text-lg font-semibold">{{ t("restore.listTitle") }}</h2>
      <p v-if="!restores.length" class="text-sm text-muted-foreground">{{ t("restore.empty") }}</p>
      <table v-else class="w-full text-left text-sm" data-testid="restore-list">
        <thead>
          <tr class="text-muted-foreground">
            <th class="py-1">{{ t("restore.columns.stack") }}</th>
            <th>{{ t("restore.columns.mode") }}</th>
            <th>{{ t("restore.columns.copy") }}</th>
            <th>{{ t("restore.columns.target") }}</th>
            <th>{{ t("restore.columns.state") }}</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="r in restores" :key="r.id" class="border-t border-border">
            <td class="py-1"><RouterLink :to="`/restores/${r.id}`" class="text-primary hover:underline">{{ r.stack_name }}</RouterLink></td>
            <td>{{ t(`restore.modes.${r.mode}`) }}</td>
            <td>{{ formatDateTime(r.copy_time, locale) }}</td>
            <td>{{ r.target_node_name }}</td>
            <td><UiBadge :tone="tone(state(r))">{{ t(`restore.states.${state(r)}`) }}</UiBadge></td>
          </tr>
        </tbody>
      </table>
    </section>
  </section>
</template>
