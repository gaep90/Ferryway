<script setup lang="ts">
// The preflight list: each check as icon plus text, with its action (accept a warning, tick a
// non-empty target, tick "overwrite these files"). Used by the restore wizard (`restore`) and,
// generalised, by the migration pages (`rows` with their text, and a `control` slot per row for
// the row's own control: macvlan interface picker, image list).
import { CircleCheck, CircleX, TriangleAlert } from "@lucide/vue";
import { computed } from "vue";
import { useI18n } from "vue-i18n";
import { checkParams, nonEmptyTargets, refusalKey, type CheckLevel, type CheckRowView, type RestoreCheck, type RestoreDetail } from "@/lib/restores";

const props = withDefaults(
  defineProps<{
    restore?: RestoreDetail | null;
    rows?: CheckRowView[];
    readonly?: boolean;
    /** Screen-reader text of each level; the restore texts by default. */
    levelLabels?: Partial<Record<CheckLevel, string>>;
    acceptLabel?: string;
    changedLabel?: string;
    testid?: string;
  }>(),
  { restore: null, rows: () => [], readonly: false, levelLabels: () => ({}), acceptLabel: "", changedLabel: "", testid: "restore-checks" },
);
const accepted = defineModel<string[]>("accepted", { required: true });
const ticked = defineModel<string[]>("ticked", { default: () => [] });
const overwriteFiles = defineModel<boolean>("overwriteFiles", { default: false });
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

interface Item extends CheckRowView {
  check: RestoreCheck | null;
}
const items = computed<Item[]>(() =>
  props.restore
    ? props.restore.checks.map((c) => ({ id: c.id, level: c.level, text: t(c.key, params(c)), check: c }))
    : props.rows.map((r) => ({ ...r, check: null })),
);
const levelText = (level: CheckLevel) => props.levelLabels[level] ?? t(`restore.checkLevels.${level}`);

const icons = { red: CircleX, yellow: TriangleAlert, green: CircleCheck };
const tones = {
  red: "text-danger-ink",
  yellow: "text-warning-ink",
  green: "text-success-ink",
};

function toggle(list: string[], value: string, on: boolean): string[] {
  return on ? [...new Set([...list, value])] : list.filter((x) => x !== value);
}
const isFiles = (c: RestoreCheck | null) => !!c && c.id === "recreate" && c.key.endsWith("files_differ");
const definitionNote = (c: RestoreCheck | null) => !!c && (c.key.endsWith("unsafe_settings") || (c.id === "recreate" && c.level !== "green"));
</script>

<template>
  <ul class="space-y-2" :data-testid="props.testid">
    <li
      v-for="c in items"
      :key="c.id"
      class="rounded-lg border border-border p-3 text-sm"
      :data-testid="`check-${c.id}`"
      :data-level="c.level"
    >
      <div class="flex items-start gap-2">
        <component :is="icons[c.level]" :class="['mt-0.5 size-4 shrink-0', tones[c.level]]" aria-hidden="true" />
        <div class="min-w-0 flex-1 space-y-1">
          <p class="break-words">
            <span class="sr-only">{{ levelText(c.level) }}: </span>
            {{ c.text }}
            <span v-if="c.changed" class="ml-1 inline-flex rounded-full bg-muted px-2 py-0.5 text-xs font-medium" :data-testid="`changed-${c.id}`">
              {{ props.changedLabel }}
            </span>
          </p>
          <p v-if="definitionNote(c.check)" class="text-xs text-muted-foreground">
            {{ t("restore.wizard.downloadDefinition") }}
          </p>
          <slot name="control" :row="c" />
          <template v-if="!props.readonly && c.level === 'yellow'">
            <template v-if="c.check && c.id === 'targets' && props.restore?.mode === 'full_stack'">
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
            <label v-if="isFiles(c.check)" class="flex items-center gap-2">
              <input v-model="overwriteFiles" type="checkbox" data-testid="tick-files" />
              {{ t("restore.wizard.tickFiles") }}
            </label>
            <label class="flex min-h-11 items-center gap-2 sm:min-h-0">
              <input
                type="checkbox"
                :checked="accepted.includes(c.id)"
                :data-testid="`accept-${c.id}`"
                @change="accepted = toggle(accepted, c.id, ($event.target as HTMLInputElement).checked)"
              />
              {{ c.acceptLabel || props.acceptLabel || t("restore.wizard.accept") }}
            </label>
          </template>
        </div>
      </div>
    </li>
  </ul>
</template>
