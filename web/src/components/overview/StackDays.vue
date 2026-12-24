<script setup lang="ts">
import { computed } from "vue";
import { useI18n } from "vue-i18n";
import type { StackRow } from "@/api/overview";
import { dayCells, lastDays, STRIP_DAYS } from "@/lib/overview";

/** The last 14 days of a stack as a strip: height and shape tell the outcome, not only colour. */
const props = defineProps<{ stack: StackRow; now: number }>();
const { t } = useI18n();

const cells = computed(() => dayCells(props.stack, lastDays(props.now, STRIP_DAYS)));
const label = computed(() => {
  const count = (state: string) => cells.value.filter((c) => c.state === state).length;
  return t("overview.days.label", { ok: count("ok"), skipped: count("skipped"), failed: count("failed") });
});
</script>

<template>
  <span role="img" :aria-label="label" :title="label" class="flex h-5 items-end gap-[3px]" data-testid="overview-strip">
    <i
      v-for="c in cells"
      :key="c.day"
      :data-state="c.state"
      :class="[
        'w-[7px] rounded-xs',
        c.state === 'ok' ? 'h-5 bg-cell' : '',
        c.state === 'failed' ? 'h-3 bg-danger' : '',
        c.state === 'skipped' ? 'h-5 border-[1.5px] border-warning' : '',
        c.state === 'none' ? 'h-[3px] bg-input' : '',
      ]"
    />
  </span>
</template>
