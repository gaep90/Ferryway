<script setup lang="ts">
import { ArrowDown, ArrowUp, Trash2 } from "@lucide/vue";
import { computed, ref, watch } from "vue";
import { useI18n } from "vue-i18n";
import type { Destination } from "@/api/destinations";
import type { Candidate, ScheduleDetail } from "@/api/schedules";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiButton from "@/components/ui/UiButton.vue";
import { nodeScope, type Scope } from "@/lib/schedules";

/**
 * What a schedule covers and where its copies go: a whole node (stacks found later join by
 * themselves) or a list of stacks, on one destination for all or on the one of each stack.
 */
const scope = defineModel<Scope>({ required: true });
const props = defineProps<{ schedule: ScheduleDetail | null; candidates: Candidate[]; destinations: Destination[] }>();
const { t } = useI18n();

const pick = ref("");
const byId = computed(() => new Map(props.candidates.map((c) => [c.stack_id, c])));
const itemsById = computed(() => new Map((props.schedule?.items ?? []).map((i) => [i.stack_id, i])));
const leftOutById = computed(() => new Map((props.schedule?.excluded ?? []).map((e) => [e.stack_id, e.stack_name])));
const nodes = computed(() => [...new Map(props.candidates.map((c) => [c.node_id, c.node_name])).entries()]);
const usable = computed(() => props.destinations.filter((d) => d.enabled || d.id === scope.value.destinationId));

function stackName(id: string): string {
  return byId.value.get(id)?.stack_name ?? itemsById.value.get(id)?.stack_name ?? leftOutById.value.get(id) ?? id;
}
function nodeName(id: string): string {
  return byId.value.get(id)?.node_name ?? itemsById.value.get(id)?.node_name ?? "";
}
function critical(id: string) {
  return byId.value.get(id)?.critical ?? null;
}

function wholeNode(nodeId: string) {
  scope.value = nodeScope(nodeId, props.candidates, props.destinations, scope.value.destinationId);
}
function chooseWhole() {
  if (!scope.value.whole) wholeNode(scope.value.nodeId || nodes.value[0]?.[0] || "");
}
function chooseSome() {
  scope.value = { ...scope.value, whole: false, excluded: [] };
}
function include(id: string, on: boolean) {
  const s = scope.value;
  scope.value = {
    ...s,
    order: on ? [...s.order, id] : s.order.filter((x) => x !== id),
    excluded: on ? s.excluded.filter((x) => x !== id) : [...s.excluded, id],
  };
}
function add() {
  if (pick.value && !scope.value.order.includes(pick.value)) {
    scope.value = { ...scope.value, order: [...scope.value.order, pick.value] };
  }
  pick.value = "";
}
function move(index: number, delta: number) {
  const next = [...scope.value.order];
  const [item] = next.splice(index, 1);
  next.splice(index + delta, 0, item!);
  scope.value = { ...scope.value, order: next };
}

/** Stacks not in the list yet, grouped by node for the picker. */
const groups = computed(() =>
  nodes.value
    .map(([id, name]) => ({ name, list: props.candidates.filter((c) => c.node_id === id && !scope.value.order.includes(c.stack_id)) }))
    .filter((g) => g.list.length > 0),
);
const withoutDestination = computed(() =>
  scope.value.destinationId ? [] : scope.value.order.filter((id) => byId.value.has(id) && !byId.value.get(id)!.destination_id).map(stackName),
);
const own = ref(false);
watch(
  () => [scope.value.destinationId, scope.value.whole] as const,
  ([id, whole]) => (own.value = !whole && !id && own.value),
);
watch(
  () => props.schedule,
  (s) => (own.value = !!s && !s.destination_id),
  { immediate: true },
);
function chooseDestination(kind: "own" | "one") {
  own.value = kind === "own";
  scope.value = { ...scope.value, destinationId: kind === "own" ? "" : scope.value.destinationId || usable.value[0]?.id || "" };
}
const radio = "mt-0.5 size-4 accent-primary";
const select = "w-full rounded-lg border border-input bg-card px-3 py-2 text-sm";
</script>

<template>
  <fieldset class="space-y-3">
    <legend class="text-sm font-medium">{{ t("schedules.scope.what") }}</legend>
    <label class="flex items-start gap-2 text-sm">
      <input type="radio" name="scope" :class="radio" :checked="scope.whole" :disabled="!nodes.length" data-testid="scope-node" @change="chooseWhole" />
      <span>
        <span class="font-medium">{{ t("schedules.scope.whole") }}</span>
        <span class="block text-muted-foreground">{{ t("schedules.scope.wholeHint") }}</span>
      </span>
    </label>
    <label class="flex items-start gap-2 text-sm">
      <input type="radio" name="scope" :class="radio" :checked="!scope.whole" data-testid="scope-some" @change="chooseSome" />
      <span class="font-medium">{{ t("schedules.scope.some") }}</span>
    </label>

    <select
      v-if="scope.whole && nodes.length > 1"
      :value="scope.nodeId"
      :aria-label="t('schedules.scope.node')"
      :class="select"
      data-testid="scope-node-pick"
      @change="wholeNode(($event.target as HTMLSelectElement).value)"
    >
      <option v-for="[id, name] in nodes" :key="id" :value="id">{{ name }}</option>
    </select>

    <p v-if="!scope.order.length && !scope.excluded.length" class="text-sm text-muted-foreground" data-testid="editor-no-stacks">
      {{ t("schedules.editor.noStacks") }}
    </p>
    <template v-else>
      <p class="text-sm text-muted-foreground">{{ t("schedules.editor.stacksHint") }}</p>
      <ol class="divide-y divide-border rounded-lg border border-border" data-testid="editor-order">
        <li v-for="(id, index) in scope.order" :key="id" class="flex items-center gap-2 px-3 py-1.5 text-sm" :data-testid="`editor-item-${index}`">
          <input
            v-if="scope.whole"
            type="checkbox"
            class="size-4 accent-primary"
            checked
            :aria-label="stackName(id)"
            :data-testid="`scope-include-${stackName(id)}`"
            @change="include(id, false)"
          />
          <span class="w-6 text-muted-foreground">{{ index + 1 }}.</span>
          <span class="min-w-0">
            <span class="font-medium break-words">{{ stackName(id) }}</span>
            <span v-if="!scope.whole" class="ml-2 text-muted-foreground">{{ t("schedules.editor.node", { node: nodeName(id) }) }}</span>
            <span v-if="critical(id)" class="block text-xs text-warning-ink">{{ t(`schedules.scope.critical.${critical(id)}`) }}</span>
          </span>
          <span class="ml-auto flex gap-1">
            <UiButton size="sm" variant="ghost" :disabled="index === 0" :aria-label="t('schedules.editor.up', { name: stackName(id) })" @click="move(index, -1)">
              <ArrowUp class="size-4" aria-hidden="true" />
            </UiButton>
            <UiButton
              size="sm"
              variant="ghost"
              :disabled="index === scope.order.length - 1"
              :aria-label="t('schedules.editor.down', { name: stackName(id) })"
              :data-testid="`editor-down-${index}`"
              @click="move(index, 1)"
            >
              <ArrowDown class="size-4" aria-hidden="true" />
            </UiButton>
            <UiButton
              v-if="!scope.whole"
              size="sm"
              variant="ghost"
              :aria-label="t('schedules.editor.remove', { name: stackName(id) })"
              @click="scope = { ...scope, order: scope.order.filter((x) => x !== id) }"
            >
              <Trash2 class="size-4" aria-hidden="true" />
            </UiButton>
          </span>
        </li>
        <li v-for="id in scope.excluded" :key="id" class="flex items-start gap-2 px-3 py-1.5 text-sm" data-testid="scope-excluded">
          <input
            type="checkbox"
            class="mt-0.5 size-4 accent-primary"
            :aria-label="stackName(id)"
            :data-testid="`scope-include-${stackName(id)}`"
            @change="include(id, true)"
          />
          <span>
            <span class="text-muted-foreground">{{ stackName(id) }}</span>
            <span v-if="critical(id)" class="block text-xs text-warning-ink">{{ t(`schedules.scope.critical.${critical(id)}`) }}</span>
          </span>
        </li>
      </ol>
    </template>
    <div v-if="!scope.whole" class="flex gap-2">
      <select v-model="pick" :aria-label="t('schedules.editor.addStack')" :class="['min-w-0 flex-1', select]" data-testid="editor-pick">
        <option value="">{{ t("schedules.editor.addStackPlaceholder") }}</option>
        <optgroup v-for="g in groups" :key="g.name" :label="t('schedules.editor.node', { node: g.name })">
          <option v-for="s in g.list" :key="s.stack_id" :value="s.stack_id">{{ s.stack_name }}</option>
        </optgroup>
      </select>
      <UiButton variant="secondary" :disabled="!pick" data-testid="editor-add" @click="add">{{ t("schedules.editor.addStack") }}</UiButton>
    </div>
  </fieldset>

  <fieldset class="space-y-3">
    <legend class="text-sm font-medium">{{ t("schedules.scope.where") }}</legend>
    <UiAlert v-if="!usable.length" variant="warning" data-testid="scope-no-destinations">
      {{ t("schedules.scope.noDestinations") }}
      <RouterLink :to="{ name: 'destinations' }" class="underline">{{ t("schedules.scope.toDestinations") }}</RouterLink>
    </UiAlert>
    <template v-else>
      <label v-if="!scope.whole" class="flex items-start gap-2 text-sm">
        <input type="radio" name="where" :class="radio" :checked="own" data-testid="scope-own" @change="chooseDestination('own')" />
        <span class="font-medium">{{ t("schedules.scope.own") }}</span>
      </label>
      <label v-if="!scope.whole" class="flex items-start gap-2 text-sm">
        <input type="radio" name="where" :class="radio" :checked="!own" data-testid="scope-one" @change="chooseDestination('one')" />
        <span>
          <span class="font-medium">{{ t("schedules.scope.one") }}</span>
          <span class="block text-muted-foreground">{{ t("schedules.scope.oneHint") }}</span>
        </span>
      </label>
      <select
        v-if="scope.whole || !own"
        :value="scope.destinationId"
        :aria-label="t('schedules.scope.where')"
        :class="select"
        data-testid="scope-destination"
        @change="scope = { ...scope, destinationId: ($event.target as HTMLSelectElement).value }"
      >
        <option value="" disabled>{{ t("schedules.scope.choose") }}</option>
        <option v-for="d in usable" :key="d.id" :value="d.id">{{ d.name }}</option>
      </select>
    </template>
    <UiAlert v-if="own && withoutDestination.length" variant="warning" data-testid="scope-without">
      {{ t("schedules.scope.without", { stacks: withoutDestination.join(", ") }) }}
    </UiAlert>
  </fieldset>
</template>
