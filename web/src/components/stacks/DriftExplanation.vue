<script setup lang="ts">
import { computed } from "vue";
import { useI18n } from "vue-i18n";
import type { StackSummary } from "@/api/types";
import UiAlert from "@/components/ui/UiAlert.vue";
import { driftState, isKnownWarning, type KnownWarning, stackKind, warningCodes } from "@/lib/stacks";
import DriftBadge from "./DriftBadge.vue";

/** What the definition state means and what to do about it. Visible to every role: it holds
 * no definition content. */
const props = withDefaults(
  defineProps<{
    stack: StackSummary;
    /** False hides "looks like a Portainer stack": a stack that a migration recreated keeps the
     * labels Portainer gave it. */
    portainerHint?: boolean;
  }>(),
  { portainerHint: true },
);
const { t } = useI18n();

const state = computed(() => driftState(props.stack));
const kind = computed(() => stackKind(props.stack));

const text = computed(() => {
  switch (state.value) {
    case "none":
      return { title: t("stack.drift.none.title"), text: t("stack.drift.none.text"), todo: "" };
    case "newer":
      return { title: t("stack.drift.newer.title"), text: t("stack.drift.newer.text"), todo: t("stack.drift.newer.todo") };
    case "moved":
      return { title: t("stack.drift.moved.title"), text: t("stack.drift.moved.text"), todo: t("stack.drift.moved.todo") };
    case "unknown":
      return { title: t("stack.drift.unknown.title"), text: t("stack.drift.unknown.text"), todo: t("stack.drift.unknown.todo") };
    case "not_applicable":
      return {
        title: t("stack.drift.not_applicable.title"),
        text:
          kind.value === "container"
            ? t("stack.drift.not_applicable.container")
            : kind.value === "portainer"
              ? t("stack.drift.not_applicable.portainer")
              : t("stack.drift.not_applicable.other"),
        todo: "",
      };
    default:
      return { title: t("stack.drift.pending.title"), text: t("stack.drift.pending.text"), todo: "" };
  }
});

const flags = computed(() => {
  const f = props.stack.definition_flags ?? {};
  const list: { key: string; text: string }[] = [];
  if (f.working_dir_mixed) list.push({ key: "working_dir_mixed", text: t("stack.drift.flags.working_dir_mixed") });
  if (f.portainer_unreachable) list.push({ key: "portainer_unreachable", text: t("stack.drift.flags.portainer_unreachable") });
  if (f.portainer_hint && props.portainerHint) list.push({ key: "portainer_hint", text: t("stack.drift.flags.portainer_hint") });
  return list;
});

const WARNING_TEXTS: Record<KnownWarning, () => string> = {
  compose_version_differs: () => t("stack.drift.warnings.compose_version_differs"),
  helper_unavailable: () => t("stack.drift.warnings.helper_unavailable"),
  helper_failed: () => t("stack.drift.warnings.helper_failed"),
  // Codes of the helper itself (agent, internal/definition/helper.go): same meaning.
  compose_version_failed: () => t("stack.drift.warnings.helper_failed"),
  compose_config_hash_failed: () => t("stack.drift.warnings.helper_failed"),
  compose_config_json_failed: () => t("stack.drift.warnings.helper_failed"),
  compose_labels_incomplete: () => t("stack.drift.warnings.compose_labels_incomplete"),
  config_files_comma: () => t("stack.drift.warnings.config_files_comma"),
  anonymous_volume: () => t("stack.drift.warnings.anonymous_volume"),
  env_file_outside_working_dir: () => t("stack.drift.warnings.env_file_outside_working_dir"),
  built_locally: () => t("stack.drift.warnings.built_locally"),
  inspect_failed: () => t("stack.drift.warnings.inspect_failed"),
  additional_files: () => t("stack.drift.warnings.additional_files"),
  definition_too_large: () => t("stack.drift.warnings.definition_too_large"),
  compose_path_is_system_path: () => t("stack.drift.warnings.compose_path_is_system_path"),
  service_not_deployed: () => t("stack.drift.warnings.service_not_deployed"),
};

function warningText(code: string): string {
  return isKnownWarning(code) ? WARNING_TEXTS[code]() : t("stack.drift.warnings.other", { code });
}

const warnings = computed(() =>
  warningCodes(props.stack.definition_flags).map((w) => ({ ...w, key: `${w.code}:${w.detail}`, text: warningText(w.code) })),
);
const severe = computed(() => state.value === "newer" || state.value === "moved" || state.value === "unknown");
</script>

<template>
  <section
    class="space-y-3 rounded-xl border border-border bg-card p-4"
    aria-labelledby="drift-title"
    data-testid="drift-explanation"
  >
    <div class="flex flex-wrap items-center gap-2">
      <h2 id="drift-title" class="font-semibold">{{ t("stack.drift.title") }}</h2>
      <DriftBadge :state="state" :source="stack.definition_source" />
    </div>
    <p class="text-sm text-foreground-soft" data-testid="drift-text">{{ text.text }}</p>
    <UiAlert v-if="text.todo" :variant="severe ? 'warning' : 'info'" data-testid="drift-todo">{{ text.todo }}</UiAlert>
    <ul v-if="flags.length || warnings.length" class="space-y-2" data-testid="drift-flags">
      <li v-for="f in flags" :key="f.key">
        <UiAlert variant="warning" :data-flag="f.key">{{ f.text }}</UiAlert>
      </li>
      <li v-for="w in warnings" :key="w.key">
        <UiAlert variant="info" :data-warning="w.code">
          {{ w.text }}
          <span v-if="w.detail" class="mt-1 block font-mono text-xs break-all" data-testid="warning-detail">{{ w.detail }}</span>
        </UiAlert>
      </li>
    </ul>
  </section>
</template>
