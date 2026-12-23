<script setup lang="ts">
import { Minus, Server, ServerOff, X } from "@lucide/vue";
import { computed, onBeforeUnmount, ref } from "vue";
import { useI18n } from "vue-i18n";
import type { StackEvent, StackRow } from "@/api/overview";
import { useLocale } from "@/i18n";
import { formatClock } from "@/lib/format";
import { byNode, dayCells, dayDate, type DayCell, lastDays } from "@/lib/overview";
import { reasonText } from "@/lib/schedules";

/** The Overview's calendar view: the copies of each stack, day by day. A day opens its details
 * under the stack's row. */
const props = defineProps<{ stacks: StackRow[]; unreachable: Set<string>; days: number; now: number }>();
const { t } = useI18n();
const { locale } = useLocale();

// A phone has room for a week.
const media = typeof window.matchMedia === "function" ? window.matchMedia("(max-width: 39.99rem)") : null;
const narrow = ref(media?.matches ?? false);
const onMedia = (e: MediaQueryListEvent) => (narrow.value = e.matches);
media?.addEventListener("change", onMedia);
onBeforeUnmount(() => media?.removeEventListener("change", onMedia));

const shown = computed(() => lastDays(props.now, narrow.value ? Math.min(7, props.days) : props.days));
const nodes = computed(() =>
  byNode(props.stacks).map((n) => ({ ...n, rows: n.stacks.map((s) => ({ stack: s, cells: dayCells(s, shown.value) })) })),
);

const open = ref<{ stack: string; day: string } | null>(null);
const isOpen = (stack: string, day: string) => open.value?.stack === stack && open.value.day === day;
function toggle(stack: string, day: string) {
  open.value = isOpen(stack, day) ? null : { stack, day };
}
const openCell = (row: { stack: StackRow; cells: DayCell[] }) =>
  open.value?.stack === row.stack.id ? row.cells.find((c) => c.day === open.value?.day && c.events.length > 0) : undefined;

const fmt = (day: string, options: Intl.DateTimeFormatOptions) => new Intl.DateTimeFormat(locale.value, options).format(dayDate(day));
const longDay = (day: string) => fmt(day, { weekday: "long", day: "numeric", month: "long" });
const cellLabel = (stack: StackRow, cell: DayCell) =>
  `${stack.name}, ${longDay(cell.day)}: ${t(`overview.calendar.${cell.state}`)}${cell.copies > 1 ? `, ${t("overview.calendar.copies", { n: cell.copies })}` : ""}`;
function eventText(e: StackEvent): string {
  const text = t("overview.calendar.event", {
    what: e.round ?? t("overview.calendar.byHand"),
    time: formatClock(e.at, locale.value),
    outcome: t(`overview.outcome.${e.outcome}`),
  });
  return e.reason ? `${text}. ${reasonText(t, e.reason)}` : text;
}

const CELL: Record<DayCell["state"], string> = {
  ok: "bg-cell text-cell-foreground",
  skipped: "border-[1.5px] border-warning bg-warning-soft text-warning-ink",
  failed: "bg-danger text-danger-foreground",
  none: "border border-border",
};
</script>

<template>
  <div class="rounded-xl border border-border bg-card p-2.5 sm:p-5" data-testid="overview-calendar">
    <div class="overflow-x-auto">
      <table class="w-full border-separate border-spacing-x-[3px] border-spacing-y-1 sm:border-spacing-x-1 text-sm">
        <thead>
          <tr>
            <th scope="col" class="w-20 text-left font-normal text-muted-foreground sm:w-36">{{ t("overview.columns.stack") }}</th>
            <th
              v-for="(d, i) in shown"
              :key="d"
              scope="col"
              :class="['min-w-5 text-center sm:min-w-7 text-xs font-normal', i === shown.length - 1 ? 'font-semibold text-foreground' : 'text-muted-foreground']"
              :aria-label="longDay(d)"
            >
              <span class="block">{{ fmt(d, { weekday: "narrow" }) }}</span>
              <span class="block">{{ fmt(d, { day: "numeric" }) }}</span>
            </th>
          </tr>
        </thead>
        <tbody v-for="n in nodes" :key="n.id">
          <tr>
            <th :colspan="shown.length + 1" scope="rowgroup" class="pt-3 text-left font-normal text-muted-foreground">
              <span class="flex flex-wrap items-center gap-x-2">
                <component :is="unreachable.has(n.id) ? ServerOff : Server" class="size-4 shrink-0" aria-hidden="true" />
                <span class="break-all">{{ n.name }}</span>
                <span v-if="unreachable.has(n.id)" class="font-medium text-warning">{{ t("overview.nodes.unreachable") }}</span>
              </span>
            </th>
          </tr>
          <template v-for="row in n.rows" :key="row.stack.id">
            <tr>
              <th scope="row" class="pr-1 text-left font-normal sm:pr-2">
                <RouterLink :to="{ name: 'stack', params: { id: row.stack.id } }" class="font-semibold break-words text-foreground hover:underline">{{
                  row.stack.name
                }}</RouterLink>
              </th>
              <td v-for="cell in row.cells" :key="cell.day" class="p-0">
                <button
                  v-if="cell.events.length > 0"
                  type="button"
                  :class="['flex h-8 w-full items-center justify-center rounded-md text-xs font-semibold aria-expanded:outline-2 aria-expanded:outline-offset-1 aria-expanded:outline-foreground', CELL[cell.state]]"
                  :aria-label="cellLabel(row.stack, cell)"
                  :aria-expanded="isOpen(row.stack.id, cell.day)"
                  :data-state="cell.state"
                  :data-testid="`overview-cell-${row.stack.id}-${cell.day}`"
                  @click="toggle(row.stack.id, cell.day)"
                >
                  <X v-if="cell.state === 'failed'" class="size-4" aria-hidden="true" />
                  <Minus v-else-if="cell.state === 'skipped'" class="size-4" aria-hidden="true" />
                  <template v-else-if="cell.copies > 1">{{ cell.copies }}</template>
                </button>
                <span v-else :class="['block h-8 rounded-md', CELL.none]" data-state="none">
                  <span class="sr-only">{{ t("overview.calendar.none") }}</span>
                </span>
              </td>
            </tr>
            <tr v-if="openCell(row)">
              <td :colspan="shown.length + 1" class="rounded-lg bg-muted px-3 py-2.5" role="status" data-testid="overview-cell-detail">
                <p class="font-medium">{{ longDay(openCell(row)!.day) }}</p>
                <ul class="mt-1 space-y-1">
                  <li v-for="(e, i) in openCell(row)!.events" :key="i">
                    {{ eventText(e) }}
                    <RouterLink v-if="e.operation_id" :to="{ name: 'operation', params: { id: e.operation_id } }" class="text-primary hover:underline">{{
                      t("overview.calendar.open")
                    }}</RouterLink>
                  </li>
                </ul>
              </td>
            </tr>
          </template>
        </tbody>
      </table>
    </div>
    <ul class="mt-4 flex flex-wrap gap-x-5 gap-y-1.5 text-xs text-muted-foreground" :aria-label="t('overview.calendar.legend')">
      <li v-for="state in ['ok', 'skipped', 'failed', 'none'] as const" :key="state" class="flex items-center gap-2">
        <span :class="['flex h-4 w-5 items-center justify-center rounded-sm', CELL[state]]" aria-hidden="true">
          <X v-if="state === 'failed'" class="size-3" />
          <Minus v-else-if="state === 'skipped'" class="size-3" />
        </span>
        {{ t(`overview.calendar.${state}`) }}
      </li>
      <li>{{ t("overview.calendar.number") }}</li>
    </ul>
  </div>
</template>
