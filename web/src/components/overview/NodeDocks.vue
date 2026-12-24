<script setup lang="ts">
import { Server, ServerOff, TriangleAlert } from "@lucide/vue";
import { computed } from "vue";
import { useI18n } from "vue-i18n";
import type { StackRow } from "@/api/overview";
import { useLocale } from "@/i18n";
import { formatDayTime } from "@/lib/format";
import { byNode } from "@/lib/overview";

/** The Overview's docks view: the stacks piled on the node that hosts them. */
const props = defineProps<{ stacks: StackRow[]; unreachable: Set<string>; now: number }>();
const { t } = useI18n();
const { locale } = useLocale();

const nodes = computed(() => byNode(props.stacks));

function look(s: StackRow): { cls: string; bad: boolean; text: string } {
  const copy = s.last_complete_copy_at
    ? t("overview.docks.copy", { at: formatDayTime(s.last_complete_copy_at, props.now, locale.value) })
    : t("overview.stacks.noCopy");
  if (s.health === "unhealthy" && !props.unreachable.has(s.node_id))
    return { cls: "border-danger-line bg-danger-soft text-danger-ink", bad: true, text: `${t("stacks.health.unhealthy")}. ${copy}` };
  if (s.without_recent_copy) return { cls: "border-warning-line bg-warning-soft text-warning-ink", bad: true, text: copy };
  if (!s.scheduled) return { cls: "border-border bg-card", bad: false, text: `${copy}. ${t("overview.stacks.noRound")}` };
  return { cls: "border-border bg-card", bad: false, text: copy };
}
</script>

<template>
  <ul class="grid grid-cols-1 items-end gap-x-5 gap-y-8 min-[28rem]:grid-cols-2 lg:grid-cols-4" data-testid="overview-docks">
    <li v-for="n in nodes" :key="n.id" class="min-w-0">
      <ul class="flex flex-col gap-1 border-b-[5px] border-foreground pb-1" :aria-label="n.name">
        <li v-for="s in n.stacks" :key="s.id">
          <RouterLink
            :to="{ name: 'stack', params: { id: s.id } }"
            :class="['block rounded-md border px-3 py-2.5 text-sm hover:border-input', look(s).cls]"
            :data-testid="`overview-box-${s.id}`"
          >
            <span class="flex items-start justify-between gap-2 font-semibold">
              <span class="break-words">{{ s.name }}</span>
              <TriangleAlert v-if="look(s).bad" class="mt-0.5 size-4 shrink-0" aria-hidden="true" />
            </span>
            <span :class="look(s).bad ? '' : 'text-muted-foreground'">{{ look(s).text }}</span>
          </RouterLink>
        </li>
      </ul>
      <p class="flex min-h-14 items-start gap-2 pt-2.5 text-sm">
        <component :is="unreachable.has(n.id) ? ServerOff : Server" class="mt-0.5 size-4 shrink-0 text-muted-foreground" aria-hidden="true" />
        <span>
          <span class="font-semibold break-all">{{ n.name }}</span>
          <span v-if="unreachable.has(n.id)" class="block font-medium text-warning">{{ t("overview.nodes.unreachable") }}</span>
        </span>
      </p>
    </li>
  </ul>
</template>
