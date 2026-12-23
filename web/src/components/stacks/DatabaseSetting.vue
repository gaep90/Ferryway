<script setup lang="ts">
import { Database, RotateCcw } from "@lucide/vue";
import { computed, ref } from "vue";
import { useI18n } from "vue-i18n";
import { stacksApi } from "@/api/endpoints";
import type { StackDetail } from "@/api/types";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiButton from "@/components/ui/UiButton.vue";
import { errorKey } from "@/lib/errors";
import { type DatabaseChoice, databaseChoice, hasDatabase } from "@/lib/stacks";

/** "Contains a database": detected value, override and "reset to automatic". */
const props = defineProps<{ stack: StackDetail; admin: boolean }>();
const emit = defineEmits<{ updated: [patch: Partial<StackDetail>] }>();
const { t } = useI18n();

const choice = computed(() => databaseChoice(props.stack));
const detected = computed(() => props.stack.has_database_detected !== false);
const busy = ref(false);
const message = ref<{ ok: boolean; text: string } | null>(null);

const VALUES: Record<DatabaseChoice, boolean | null> = { auto: null, yes: true, no: false };

const choices = ref<HTMLFieldSetElement | null>(null);
async function choose(next: DatabaseChoice) {
  if (next === choice.value || busy.value) return;
  busy.value = true;
  message.value = null;
  const value = VALUES[next];
  try {
    const answer = await stacksApi.setDatabase(props.stack.id, value);
    emit(
      "updated",
      answer && typeof answer === "object" && "id" in answer
        ? answer
        : { has_database_override: value, has_database: value ?? detected.value },
    );
    message.value = { ok: true, text: t("stack.settings.saved") };
  } catch (err) {
    message.value = { ok: false, text: t(errorKey(err)) };
    // The browser already moved the mark: put it back on the choice that is still valid.
    for (const el of choices.value?.querySelectorAll("input") ?? []) el.checked = el.value === choice.value;
  } finally {
    busy.value = false;
  }
}

const options = computed(() => [
  { value: "auto" as const, label: t("stack.settings.auto"), hint: t("stack.settings.autoHint") },
  { value: "yes" as const, label: t("stack.settings.forceYes"), hint: "" },
  { value: "no" as const, label: t("stack.settings.forceNo"), hint: "" },
]);
</script>

<template>
  <section
    class="space-y-4 rounded-xl border border-border bg-card p-5"
    aria-labelledby="database-title"
    data-testid="database-setting"
  >
    <div>
      <h3 id="database-title" class="flex items-center gap-2 text-lg font-semibold">
        <Database class="size-5 text-muted-foreground" aria-hidden="true" />
        {{ t("stack.settings.database") }}:
        <span data-testid="database-effective">{{ hasDatabase(stack) ? t("stack.settings.yes") : t("stack.settings.no") }}</span>
      </h3>
      <p class="mt-1 max-w-3xl text-sm text-muted-foreground">{{ t("stack.settings.databaseIntro") }}</p>
      <p class="mt-2 text-sm" data-testid="database-detected">
        {{ t("stack.settings.detected", { value: detected ? t("stack.settings.yes") : t("stack.settings.no") }) }}
      </p>
    </div>
    <fieldset v-if="admin" ref="choices" class="space-y-2" :disabled="busy">
      <legend class="sr-only">{{ t("stack.settings.database") }}</legend>
      <label v-for="o in options" :key="o.value" class="flex items-start gap-2 text-sm">
        <input
          type="radio"
          name="database"
          :value="o.value"
          :checked="choice === o.value"
          class="mt-0.5 size-4 accent-primary"
          :data-testid="`database-${o.value}`"
          @change="choose(o.value)"
        />
        <span>
          <span class="font-medium">{{ o.label }}</span>
          <span v-if="o.hint" class="block text-muted-foreground">{{ o.hint }}</span>
        </span>
      </label>
    </fieldset>
    <p v-else class="text-sm text-muted-foreground">{{ t("stack.settings.readOnly") }}</p>
    <UiButton v-if="admin && choice !== 'auto'" variant="secondary" size="sm" :loading="busy" data-testid="database-reset" @click="choose('auto')">
      <RotateCcw class="size-4" aria-hidden="true" />
      {{ t("stack.settings.reset") }}
    </UiButton>
    <UiAlert v-if="message" :variant="message.ok ? 'success' : 'error'">{{ message.text }}</UiAlert>
  </section>
</template>
