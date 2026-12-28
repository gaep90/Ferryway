<script setup lang="ts">
// The five steps of a migration as an ordered list (number plus name, never colour only), the
// current one marked with aria-current="step". On a phone only "Step n of 5: name" shows.
import { Ban, Check } from "@lucide/vue";
import { computed } from "vue";
import { useI18n } from "vue-i18n";

const props = defineProps<{ step: number; stopped?: boolean; /** Every step is done. */ finished?: boolean }>();
const { t } = useI18n();
const NAMES = ["target", "checks", "precopy", "switch", "confirm"] as const;
const current = computed(() => t(`migration.wizard.${NAMES[props.step - 1] ?? "target"}`));
</script>

<template>
  <nav :aria-label="t('migration.wizard.label')" data-testid="migration-steps">
    <p class="text-sm font-medium sm:hidden" data-testid="migration-step-short">
      {{ t("migration.wizard.stepOf", { n: step, name: current }) }}
      <span v-if="stopped" class="text-warning-ink">({{ t("migration.wizard.stopped") }})</span>
    </p>
    <ol class="hidden flex-wrap gap-2 text-sm sm:flex">
      <li
        v-for="(name, i) in NAMES"
        :key="name"
        :class="[
          'inline-flex items-center gap-1 rounded-full px-3 py-1',
          step === i + 1 && !finished ? (stopped ? 'bg-warning-soft text-warning-ink ring-1 ring-warning-line' : 'bg-primary text-primary-foreground') : 'bg-muted',
        ]"
        :aria-current="step === i + 1 && !finished ? 'step' : undefined"
        :data-testid="`migration-step-${name}`"
      >
        <Check v-if="i + 1 < step || finished" class="size-3.5" aria-hidden="true" />
        <Ban v-if="stopped && step === i + 1" class="size-3.5" aria-hidden="true" />
        {{ i + 1 }}. {{ t(`migration.wizard.${name}`) }}
        <span v-if="i + 1 < step || finished" class="sr-only">({{ t("migration.wizard.done") }})</span>
        <span v-if="stopped && step === i + 1">({{ t("migration.wizard.stopped") }})</span>
      </li>
    </ol>
  </nav>
</template>
