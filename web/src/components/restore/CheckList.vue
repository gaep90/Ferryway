<script setup lang="ts">
// The preflight list: each check as icon plus text, with its action (accept a warning, tick a
// non-empty target, tick "overwrite these files").
import { CircleCheck, CircleX, TriangleAlert } from "@lucide/vue";
import { useI18n } from "vue-i18n";
import { checkParams, nonEmptyTargets, type RestoreCheck, type RestoreDetail } from "@/lib/restores";

const props = defineProps<{ restore: RestoreDetail; readonly?: boolean }>();
const accepted = defineModel<string[]>("accepted", { required: true });
const ticked = defineModel<string[]>("ticked", { required: true });
const overwriteFiles = defineModel<boolean>("overwriteFiles", { required: true });
const { t } = useI18n();

const icons = { red: CircleX, yellow: TriangleAlert, green: CircleCheck };
const tones = {
  red: "text-red-700 dark:text-red-400",
  yellow: "text-amber-700 dark:text-amber-400",
  green: "text-emerald-700 dark:text-emerald-400",
};

function toggle(list: string[], value: string, on: boolean): string[] {
  return on ? [...new Set([...list, value])] : list.filter((x) => x !== value);
}
const isFiles = (c: RestoreCheck) => c.id === "recreate" && c.key.endsWith("files_differ");
</script>

<template>
  <ul class="space-y-2" data-testid="restore-checks">
    <li
      v-for="c in props.restore.checks"
      :key="c.id"
      class="rounded-lg border border-zinc-200 p-3 text-sm dark:border-zinc-700"
      :data-testid="`check-${c.id}`"
      :data-level="c.level"
    >
      <div class="flex items-start gap-2">
        <component :is="icons[c.level]" :class="['mt-0.5 size-4 shrink-0', tones[c.level]]" aria-hidden="true" />
        <div class="space-y-1">
          <p>
            <span class="sr-only">{{ t(`restore.checkLevels.${c.level}`) }}: </span>
            {{ t(c.key, checkParams(c)) }}
          </p>
          <p v-if="c.key.endsWith('unsafe_settings') || c.id === 'recreate' && c.level !== 'green'" class="text-xs text-zinc-600 dark:text-zinc-400">
            {{ t("restore.wizard.downloadDefinition") }}
          </p>
          <template v-if="!props.readonly && c.level === 'yellow'">
            <template v-if="c.id === 'targets' && props.restore.mode === 'full_stack'">
              <label v-for="target in nonEmptyTargets(props.restore)" :key="target" class="flex items-center gap-2">
                <input
                  type="checkbox"
                  :checked="ticked.includes(target)"
                  :data-testid="`tick-${target}`"
                  @change="ticked = toggle(ticked, target, ($event.target as HTMLInputElement).checked)"
                />
                {{ t("restore.wizard.tickTarget", { target }) }}
              </label>
            </template>
            <label v-if="isFiles(c)" class="flex items-center gap-2">
              <input v-model="overwriteFiles" type="checkbox" data-testid="tick-files" />
              {{ t("restore.wizard.tickFiles") }}
            </label>
            <label class="flex items-center gap-2">
              <input
                type="checkbox"
                :checked="accepted.includes(c.id)"
                :data-testid="`accept-${c.id}`"
                @change="accepted = toggle(accepted, c.id, ($event.target as HTMLInputElement).checked)"
              />
              {{ t("restore.wizard.accept") }}
            </label>
          </template>
        </div>
      </div>
    </li>
  </ul>
</template>
