<script setup lang="ts">
import { Box, CircleCheck, CircleMinus, Folder, HardDrive, Lock, Network, Package } from "@lucide/vue";
import { computed, reactive } from "vue";
import { useI18n } from "vue-i18n";
import { stacksApi } from "@/api/endpoints";
import type { ComponentKind, StackComponent, StackDetail } from "@/api/types";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiBadge from "@/components/ui/UiBadge.vue";
import UiSwitch from "@/components/ui/UiSwitch.vue";
import { useLocale } from "@/i18n";
import { errorKey } from "@/lib/errors";
import { COMPONENT_KINDS, containerHealth, formatBytes, isChoosable, isIncluded, isOneOff, stackKind } from "@/lib/stacks";
import HealthLabel from "./HealthLabel.vue";

/** Components of a stack: volumes, binds and images with the include choice (administrators);
 * containers and networks listed without a choice, since they are part of the definition. */
const props = defineProps<{ stack: StackDetail; admin: boolean }>();
const emit = defineEmits<{ updated: [component: StackComponent] }>();
const { t } = useI18n();
const { locale } = useLocale();

const icons: Record<ComponentKind, typeof Box> = {
  container: Box,
  volume: HardDrive,
  bind: Folder,
  image: Package,
  network: Network,
};

const sectionTitle: Record<ComponentKind, () => string> = {
  container: () => t("stack.components.sections.container"),
  volume: () => t("stack.components.sections.volume"),
  bind: () => t("stack.components.sections.bind"),
  image: () => t("stack.components.sections.image"),
  network: () => t("stack.components.sections.network"),
};

const sections = computed(() =>
  COMPONENT_KINDS.map((kind) => ({
    kind,
    items: props.stack.components.filter((c) => c.kind === kind).sort((a, b) => a.key.localeCompare(b.key)),
  })),
);

const isContainerUnit = computed(() => stackKind(props.stack) === "container");

const lockedText: Record<string, () => string> = {
  system_path: () => t("stack.components.locked.system_path"),
  network_volume: () => t("stack.components.locked.network_volume"),
  ferryway: () => t("stack.components.locked.ferryway"),
};

const containerState: Record<string, () => string> = {
  running: () => t("stack.components.state.running"),
  exited: () => t("stack.components.state.exited"),
  created: () => t("stack.components.state.created"),
  paused: () => t("stack.components.state.paused"),
  restarting: () => t("stack.components.state.restarting"),
  dead: () => t("stack.components.state.dead"),
  removing: () => t("stack.components.state.removing"),
};

function stateText(state: string | undefined): string {
  if (!state) return t("common.unknown");
  return containerState[state]?.() ?? state;
}

function volumeKind(c: StackComponent): string {
  const kind = c.summary?.kind;
  switch (kind) {
    case "local":
      return t("stack.components.volumeKind.local");
    case "bind_backed":
      return t("stack.components.volumeKind.bind_backed");
    case "nfs":
      return t("stack.components.volumeKind.nfs");
    case "cifs":
      return t("stack.components.volumeKind.cifs");
    case "plugin":
      return t("stack.components.volumeKind.plugin", { driver: c.summary?.driver ?? "" });
    default:
      return c.summary?.driver ?? "";
  }
}

function originText(origin: string | undefined): string {
  if (origin === "pulled") return t("stack.components.origin.pulled");
  if (origin === "built") return t("stack.components.origin.built");
  return t("stack.components.origin.unknown");
}

function destinations(c: StackComponent): string[] {
  const s = c.summary;
  if (!s) return [];
  if (Array.isArray(s.destinations)) return s.destinations;
  return s.destination ? [s.destination] : [];
}

const busy = reactive<Record<string, boolean>>({});
const errors = reactive<Record<string, string>>({});
const saved = reactive<Record<string, string>>({});

async function setIncluded(c: StackComponent, include: boolean) {
  busy[c.id] = true;
  errors[c.id] = "";
  saved[c.id] = "";
  // Including again goes back to the default (included), so a later change of default applies.
  const value = include ? null : false;
  try {
    const answer = await stacksApi.setIncluded(props.stack.id, c.id, value);
    const next: StackComponent =
      answer && typeof answer === "object" && "id" in answer
        ? answer
        : { ...c, included: include, included_override: value };
    emit("updated", next);
    saved[c.id] = t("stack.components.saved", {
      name: c.key,
      state: include ? t("stack.components.includedState") : t("stack.components.excludedState"),
    });
  } catch (err) {
    errors[c.id] = t(errorKey(err, "component"));
  } finally {
    busy[c.id] = false;
  }
}
</script>

<template>
  <div class="space-y-5" data-testid="stack-components">
    <p class="max-w-3xl text-sm text-zinc-600 dark:text-zinc-400">
      {{ isContainerUnit ? t("stack.components.containerIntro") : t("stack.components.intro") }}
    </p>
    <section
      v-for="section in sections"
      :key="section.kind"
      class="rounded-xl border border-zinc-200 bg-white dark:border-zinc-800 dark:bg-zinc-900"
      :aria-labelledby="`section-${section.kind}`"
      :data-testid="`section-${section.kind}`"
    >
      <h3 :id="`section-${section.kind}`" class="flex items-center gap-2 border-b border-zinc-200 px-4 py-2.5 font-semibold dark:border-zinc-800">
        <component :is="icons[section.kind]" class="size-4 text-zinc-500" aria-hidden="true" />
        {{ sectionTitle[section.kind]() }}
        <span class="text-sm font-normal text-zinc-500">({{ section.items.length }})</span>
      </h3>
      <p v-if="section.kind === 'image' && section.items.length" class="px-4 pt-2 text-xs text-zinc-600 dark:text-zinc-400">
        {{ t("stack.components.imageHint") }}
      </p>
      <p v-if="section.items.length === 0" class="px-4 py-3 text-sm text-zinc-500">{{ t("stack.components.none") }}</p>
      <ul v-else class="divide-y divide-zinc-200 dark:divide-zinc-800">
        <li
          v-for="c in section.items"
          :key="c.id"
          :class="['flex flex-wrap items-start justify-between gap-3 px-4 py-3 text-sm', isOneOff(c) || c.present === false ? 'opacity-60' : '']"
          :data-testid="`component-${c.kind}-${c.key}`"
        >
          <div class="min-w-0 flex-1 space-y-1">
            <p class="font-mono text-sm break-all">{{ c.key }}</p>
            <!-- container -->
            <template v-if="c.kind === 'container'">
              <p class="flex flex-wrap items-center gap-2 text-xs text-zinc-600 dark:text-zinc-400">
                <span>{{ stateText(c.summary?.state) }}</span>
                <HealthLabel v-if="typeof c.summary?.health === 'string'" :state="containerHealth(c.summary.health)" />
                <span v-if="c.summary?.compose?.service">{{ t("stack.components.service", { service: c.summary.compose.service }) }}</span>
                <span v-if="c.summary?.restart_policy">{{ t("stack.components.restart", { policy: c.summary.restart_policy }) }}</span>
              </p>
              <p v-if="c.summary?.image_ref" class="font-mono text-xs break-all text-zinc-500">{{ c.summary.image_ref }}</p>
              <p v-if="isOneOff(c)" class="text-xs text-zinc-600 dark:text-zinc-400" data-testid="one-off">
                <UiBadge>{{ t("stack.components.oneOff") }}</UiBadge>
                {{ t("stack.components.oneOffHint") }}
              </p>
            </template>
            <!-- volume -->
            <template v-else-if="c.kind === 'volume'">
              <p class="text-xs text-zinc-600 dark:text-zinc-400">
                {{ volumeKind(c) }}<template v-if="c.summary?.anonymous"> · {{ t("stack.components.anonymous") }}</template>
              </p>
              <p v-for="d in destinations(c)" :key="d" class="text-xs text-zinc-500">{{ t("stack.components.mountedAt", { path: d }) }}</p>
            </template>
            <!-- bind -->
            <template v-else-if="c.kind === 'bind'">
              <p v-for="d in destinations(c)" :key="d" class="text-xs text-zinc-500">
                {{ t("stack.components.mountedAt", { path: d }) }}
                <template v-if="c.summary?.read_only"> · {{ t("stack.components.readOnly") }}</template>
              </p>
            </template>
            <!-- image -->
            <template v-else-if="c.kind === 'image'">
              <p class="text-xs text-zinc-600 dark:text-zinc-400" data-testid="image-origin">
                {{ originText(c.summary?.origin) }}
                <template v-if="typeof c.summary?.size_bytes === 'number'"> · {{ formatBytes(c.summary.size_bytes, locale) }}</template>
              </p>
            </template>
            <!-- network -->
            <template v-else-if="c.kind === 'network'">
              <p v-if="c.summary?.driver" class="text-xs text-zinc-600 dark:text-zinc-400">{{ c.summary.driver }}</p>
            </template>
            <UiBadge v-if="c.present === false" tone="warning">{{ t("stack.components.notPresent") }}</UiBadge>
            <UiAlert v-if="errors[c.id]" variant="error">{{ errors[c.id] }}</UiAlert>
            <p v-if="saved[c.id]" class="sr-only" role="status">{{ saved[c.id] }}</p>
          </div>

          <div class="shrink-0">
            <template v-if="c.kind === 'container' || c.kind === 'network'">
              <span class="text-xs text-zinc-600 dark:text-zinc-400" data-testid="always-saved">{{ t("stack.components.alwaysSaved") }}</span>
            </template>
            <UiBadge v-else-if="c.locked_reason" :icon="Lock" data-testid="locked">
              {{ lockedText[c.locked_reason]?.() ?? c.locked_reason }}
            </UiBadge>
            <UiSwitch
              v-else-if="admin && isChoosable(c)"
              :checked="isIncluded(c)"
              :label="`${t('stack.components.include')}: ${c.key}`"
              :on-text="t('stack.components.includedState')"
              :off-text="t('stack.components.excludedState')"
              :busy="busy[c.id]"
              :data-testid="`include-${c.key}`"
              @change="(v: boolean) => setIncluded(c, v)"
            />
            <UiBadge v-else :tone="isIncluded(c) ? 'success' : 'neutral'" :icon="isIncluded(c) ? CircleCheck : CircleMinus" data-testid="included-state">
              {{ isIncluded(c) ? t("stack.components.includedState") : t("stack.components.excludedState") }}
            </UiBadge>
          </div>
        </li>
      </ul>
    </section>
  </div>
</template>
