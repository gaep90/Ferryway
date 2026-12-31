<script setup lang="ts">
import { CircleCheck, CircleX, TriangleAlert } from "@lucide/vue";
import { useI18n } from "vue-i18n";
import type { TestResult } from "@/api/destinations";
import UiAlert from "@/components/ui/UiAlert.vue";
import { useLocale } from "@/i18n";

/** The steps of a destination test, each with text and icon (never colour alone). */
defineProps<{ result: TestResult }>();
const { t, te } = useI18n();
const { locale } = useLocale();

/** Seconds with one decimal: a step usually takes less than one second. */
const seconds = (ms: number) =>
  new Intl.NumberFormat(locale.value, { style: "unit", unit: "second", unitDisplay: "long", maximumFractionDigits: 1 }).format(Math.max(0.1, ms / 1000));

function stepLabel(name: string): string {
  const key = `destinations.test.steps.${name}`;
  return te(key) ? t(key) : name;
}
</script>

<template>
  <div class="space-y-2" data-testid="destination-test-result">
    <UiAlert :variant="result.ok ? 'success' : 'error'">
      {{ result.ok ? t("destinations.test.ok") : t("destinations.test.failed") }}
    </UiAlert>
    <ol class="space-y-1 text-sm">
      <li v-for="s in result.steps" :key="s.name" class="flex items-start gap-2" :data-testid="`step-${s.name}`">
        <TriangleAlert v-if="s.warning" class="mt-0.5 size-4 shrink-0 text-warning" aria-hidden="true" />
        <CircleCheck v-else-if="s.ok" class="mt-0.5 size-4 shrink-0 text-success" aria-hidden="true" />
        <CircleX v-else class="mt-0.5 size-4 shrink-0 text-danger" aria-hidden="true" />
        <span class="min-w-0">
          <span class="font-medium">{{ stepLabel(s.name) }}</span>
          <span class="sr-only">: {{ s.ok ? t("destinations.test.stepPassed") : t("destinations.test.stepFailed") }}</span>
          <span v-if="s.duration_ms" class="text-muted-foreground"> · {{ seconds(s.duration_ms) }}</span>
          <span v-if="s.name === 'existing_data' && s.warning" class="block text-warning-ink">
            {{ t("destinations.test.existingData") }}
          </span>
          <span v-else-if="s.message === 'not reported'" class="block text-foreground-soft">{{ t("destinations.space.notReported") }}</span>
          <span v-else-if="s.message === 'inside the container'" class="block text-foreground-soft">{{ t("destinations.test.insideContainer") }}</span>
          <span v-else-if="s.message" class="block font-mono text-xs break-all text-foreground-soft">{{ s.message }}</span>
        </span>
      </li>
    </ol>
  </div>
</template>
