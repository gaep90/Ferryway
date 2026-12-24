<script setup lang="ts">
import { Server, ServerOff } from "@lucide/vue";
import { computed } from "vue";
import { useI18n } from "vue-i18n";
import type { StackRow } from "@/api/overview";
import type { OverviewColumn, OverviewPrefs } from "@/api/types";
import HealthLabel from "@/components/stacks/HealthLabel.vue";
import { useLocale } from "@/i18n";
import { formatBytes, formatDateTime, formatDayTime } from "@/lib/format";
import { byNode, COLUMNS, needsAttention } from "@/lib/overview";
import StackDays from "./StackDays.vue";

/** The Overview's table view: one row per stack, by node or with the problems first. */
const props = defineProps<{ stacks: StackRow[]; unreachable: Set<string>; prefs: OverviewPrefs; now: number }>();
const { t } = useI18n();
const { locale } = useLocale();

const columns = computed(() => COLUMNS.filter((c) => props.prefs.columns.includes(c)));
const groups = computed(() => {
  if (props.prefs.grouping === "node") return byNode(props.stacks);
  const bad = (s: StackRow) => (needsAttention(s, props.unreachable) ? 0 : 1);
  return [{ id: "", name: "", stacks: [...props.stacks].sort((a, b) => bad(a) - bad(b)) }];
});

/** On a phone the name, the health and the last copy stay. */
const NARROW: Record<OverviewColumn, string> = {
  kind: "hidden lg:table-cell",
  health: "",
  last: "",
  days: "hidden md:table-cell",
  next: "hidden sm:table-cell",
  size: "hidden md:table-cell text-right",
};
const pad = computed(() => (props.prefs.density === "compact" ? "py-1.5" : "py-3"));
</script>

<template>
  <div class="overflow-x-auto rounded-xl border border-border bg-card" data-testid="overview-table">
    <table class="w-full border-collapse text-left text-sm">
      <thead>
        <tr class="border-b border-border text-muted-foreground">
          <th scope="col" class="py-2.5 pr-1.5 pl-3 font-normal sm:pr-3 sm:pl-5">{{ t("overview.columns.stack") }}</th>
          <th v-for="c in columns" :key="c" scope="col" :class="['px-1.5 py-2.5 font-normal sm:px-3 sm:whitespace-nowrap', NARROW[c]]" :data-column="c">
            {{ t(`overview.columns.${c}`) }}
          </th>
        </tr>
      </thead>
      <tbody v-for="group in groups" :key="group.id" class="border-t border-border first-of-type:border-t-0">
        <tr v-if="group.id">
          <th :colspan="columns.length + 1" scope="rowgroup" class="px-3 pt-4 pb-1 font-normal text-muted-foreground sm:px-5">
            <span class="flex flex-wrap items-center gap-x-2">
              <component :is="unreachable.has(group.id) ? ServerOff : Server" class="size-4 shrink-0" aria-hidden="true" />
              <span class="break-all">{{ group.name }}</span>
              <span v-if="unreachable.has(group.id)" class="font-medium text-warning">{{ t("overview.nodes.unreachable") }}</span>
            </span>
          </th>
        </tr>
        <tr
          v-for="(s, i) in group.stacks"
          :key="s.id"
          :class="['hover:bg-muted', i > 0 ? 'border-t border-border' : '']"
          :data-testid="`overview-stack-${s.id}`"
        >
          <th scope="row" :class="['pr-1.5 pl-3 font-normal sm:pr-3 sm:pl-5', pad]">
            <RouterLink :to="{ name: 'stack', params: { id: s.id } }" class="font-semibold break-words text-foreground hover:underline">{{
              s.name
            }}</RouterLink>
            <span v-if="!group.id" class="block text-xs break-all text-muted-foreground">{{ s.node }}</span>
          </th>
          <td v-for="c in columns" :key="c" :class="['px-1.5 last:pr-3 sm:px-3', c === 'health' ? '' : 'sm:whitespace-nowrap', pad, NARROW[c]]" :data-column="c">
            <span v-if="c === 'kind'" class="text-muted-foreground">{{ t(`overview.kind.${s.kind === "single" ? "container" : s.kind}`) }}</span>
            <template v-else-if="c === 'health'">
              <!-- What a silent node said before it went away is not today's health. -->
              <HealthLabel v-if="unreachable.has(s.node_id)" state="unknown" />
              <HealthLabel v-else-if="s.health === 'unhealthy' || s.health === 'starting'" :state="s.health" />
              <span v-else class="text-muted-foreground">{{ s.health === "none" ? t("overview.stacks.noCheck") : t(`stacks.health.${s.health}`) }}</span>
            </template>
            <span
              v-else-if="c === 'last'"
              :class="s.without_recent_copy ? 'font-medium text-warning' : ''"
              :title="formatDateTime(s.last_complete_copy_at, locale)"
            >
              {{ s.last_complete_copy_at ? formatDayTime(s.last_complete_copy_at, now, locale) : t("overview.stacks.noCopy") }}
              <span v-if="s.without_recent_copy && s.last_complete_copy_at" class="sr-only">, {{ t("overview.stacks.notRecent") }}</span>
            </span>
            <StackDays v-else-if="c === 'days'" :stack="s" :now="now" />
            <span v-else-if="c === 'next'" :class="s.scheduled ? 'text-muted-foreground' : 'font-medium text-warning'">
              {{ s.next_run_at ? formatDayTime(s.next_run_at, now, locale) : s.scheduled ? t("overview.stacks.nextUnknown") : t("overview.stacks.noRound") }}
            </span>
            <span v-else>{{ s.last_copy_bytes === null ? t("overview.stacks.sizeUnknown") : formatBytes(s.last_copy_bytes, locale) }}</span>
          </td>
        </tr>
      </tbody>
    </table>
  </div>
</template>
