<script setup lang="ts">
// The preflight list: each check as icon plus text, with its action (accept a warning, tick a
// non-empty target, tick "overwrite these files").
import { CircleCheck, CircleX, TriangleAlert } from "@lucide/vue";
import { useI18n } from "vue-i18n";
import { checkParams, nonEmptyTargets, refusalKey, type RestoreCheck, type RestoreDetail } from "@/lib/restores";

const props = defineProps<{ restore: RestoreDetail; readonly?: boolean }>();
const accepted = defineModel<string[]>("accepted", { required: true });
const ticked = defineModel<string[]>("ticked", { required: true });
const overwriteFiles = defineModel<boolean>("overwriteFiles", { required: true });
const { t, te } = useI18n();

/** The check's parameters; a code among them (route reason, refusal, repository status) is
 * shown as its text. */
function params(c: RestoreCheck): Record<string, string | number> {
  const p = checkParams(c);
  const key = `restore.routeReasons.${p.reason}`;
  if (c.key === "restore.checks.route_fallback" && te(key)) p.reason = t(key);
  if ("code" in p) p.code = t(refusalKey(c.params.code));
  if (c.key === "restore.checks.repository_unusable") {
    const status = `destinations.repositories.statuses.${p.status}`;
    if (te(status)) p.status = t(status);
  }
  return p;
}

const icons = { red: CircleX, yellow: TriangleAlert, green: CircleCheck };
const tones = {
  red: "text-danger-ink",
  yellow: "text-warning-ink",
  green: "text-success-ink",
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
      class="rounded-lg border border-border p-3 text-sm"
      :data-testid="`check-${c.id}`"
      :data-level="c.level"
    >
      <div class="flex items-start gap-2">
        <component :is="icons[c.level]" :class="['mt-0.5 size-4 shrink-0', tones[c.level]]" aria-hidden="true" />
        <div class="space-y-1">
          <p>
            <span class="sr-only">{{ t(`restore.checkLevels.${c.level}`) }}: </span>
            {{ t(c.key, params(c)) }}
          </p>
          <p v-if="c.key.endsWith('unsafe_settings') || c.id === 'recreate' && c.level !== 'green'" class="text-xs text-muted-foreground">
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
