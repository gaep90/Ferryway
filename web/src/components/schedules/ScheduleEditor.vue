<script setup lang="ts">
import { ArrowDown, ArrowUp, Trash2 } from "@lucide/vue";
import { computed, ref, watch } from "vue";
import { useI18n } from "vue-i18n";
import { stacksApi } from "@/api/endpoints";
import { type PreviewRun, type ScheduleDetail, schedulesApi, type SchedulePatch } from "@/api/schedules";
import type { StackSummary } from "@/api/types";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiButton from "@/components/ui/UiButton.vue";
import UiDialog from "@/components/ui/UiDialog.vue";
import UiInput from "@/components/ui/UiInput.vue";
import { useLocale } from "@/i18n";
import { ALL_DAYS, dayName, formatInZone, isTime, scheduleErrorKey, timeZones, WORK_DAYS } from "@/lib/schedules";

/** Create or edit a round: time, days, zone, stacks in order, write-only heartbeat addresses. */
const open = defineModel<boolean>("open", { required: true });
const props = defineProps<{ schedule: ScheduleDetail | null; installationZone: string }>();
const emit = defineEmits<{ saved: [schedule: ScheduleDetail] }>();
const { t } = useI18n();
const { locale } = useLocale();

type PingMode = "keep" | "replace" | "remove";

const name = ref("");
const time = ref("02:30");
const days = ref<number[]>([...ALL_DAYS]);
const zone = ref("");
const zoneFilter = ref("");
const enabled = ref(true);
const order = ref<string[]>([]);
const pick = ref("");
const stacks = ref<StackSummary[]>([]);
const ping = ref<Record<"success" | "failure", { mode: PingMode; value: string }>>({
  success: { mode: "replace", value: "" },
  failure: { mode: "replace", value: "" },
});
const saving = ref(false);
const error = ref("");
const preview = ref<PreviewRun[]>([]);

function reset() {
  const s = props.schedule;
  name.value = s?.name ?? "";
  time.value = s?.time ?? "02:30";
  days.value = s ? [...s.weekdays] : [...ALL_DAYS];
  zone.value = s?.time_zone ?? props.installationZone;
  zoneFilter.value = "";
  enabled.value = s?.enabled ?? true;
  order.value = s ? s.items.map((i) => i.stack_id) : [];
  pick.value = "";
  ping.value = {
    success: { mode: s?.ping_success_set ? "keep" : "replace", value: "" },
    failure: { mode: s?.ping_failure_set ? "keep" : "replace", value: "" },
  };
  error.value = "";
}

watch(
  open,
  async (now) => {
    if (!now) return;
    reset();
    try {
      stacks.value = (await stacksApi.list()).filter((s) => s.status === "present" || order.value.includes(s.id));
    } catch (err) {
      error.value = t(scheduleErrorKey(err));
    }
  },
  { immediate: true },
);

const byId = computed(() => new Map(stacks.value.map((s) => [s.id, s])));
const itemsById = computed(() => new Map((props.schedule?.items ?? []).map((i) => [i.stack_id, i])));
function stackName(id: string): string {
  return byId.value.get(id)?.name ?? itemsById.value.get(id)?.stack_name ?? id;
}
function nodeName(id: string): string {
  return byId.value.get(id)?.node_name ?? itemsById.value.get(id)?.node_name ?? "";
}

/** Stacks not in the round yet, grouped by node for the picker. */
const groups = computed(() => {
  const out = new Map<string, StackSummary[]>();
  for (const s of stacks.value) {
    if (order.value.includes(s.id)) continue;
    const node = s.node_name ?? s.node_id;
    out.set(node, [...(out.get(node) ?? []), s]);
  }
  return [...out.entries()].sort(([a], [b]) => a.localeCompare(b));
});

function add() {
  if (pick.value && !order.value.includes(pick.value)) order.value = [...order.value, pick.value];
  pick.value = "";
}
function move(index: number, delta: number) {
  const next = [...order.value];
  const [item] = next.splice(index, 1);
  next.splice(index + delta, 0, item!);
  order.value = next;
}
function remove(index: number) {
  order.value = order.value.filter((_, i) => i !== index);
}

function toggleDay(day: number) {
  days.value = days.value.includes(day) ? days.value.filter((d) => d !== day) : [...days.value, day].sort((a, b) => a - b);
}

const zones = computed(() => {
  const all = timeZones();
  const list = all.includes(zone.value) || !zone.value ? all : [zone.value, ...all];
  const filter = zoneFilter.value.trim().toLowerCase();
  return filter ? list.filter((z) => z.toLowerCase().includes(filter) || z === zone.value) : list;
});
function zoneLabel(z: string): string {
  return z === props.installationZone ? t("schedules.editor.zoneInstallation", { zone: z }) : z;
}

const timeError = computed(() => (isTime(time.value) ? "" : t("schedules.editor.timeInvalid")));
const daysError = computed(() => (days.value.length ? "" : t("schedules.editor.daysInvalid")));

let previewSeq = 0;
watch(
  [time, days, zone, open],
  async () => {
    const seq = ++previewSeq;
    if (!open.value || timeError.value || daysError.value) {
      preview.value = [];
      return;
    }
    try {
      const runs = await schedulesApi.preview(time.value, days.value, zone.value || null);
      if (seq === previewSeq) preview.value = runs;
    } catch {
      if (seq === previewSeq) preview.value = [];
    }
  },
  { immediate: true },
);

function previewNote(run: PreviewRun): string {
  let date = run.local.slice(0, 10);
  try {
    date = new Intl.DateTimeFormat(locale.value, { dateStyle: "medium", timeZone: zone.value }).format(new Date(run.at));
  } catch {
    // an unknown zone keeps the ISO date
  }
  if (run.shifted) {
    return t("schedules.editor.shifted", { time: time.value, date, at: formatInZone(run.at, zone.value, locale.value, false) });
  }
  if (run.repeated) return t("schedules.editor.repeated", { time: time.value, date });
  return "";
}

type Kind = "success" | "failure";
const KINDS: readonly Kind[] = ["success", "failure"];
function isSet(kind: Kind): boolean {
  const s = props.schedule;
  return !!s && (kind === "success" ? s.ping_success_set : s.ping_failure_set);
}
function hintOf(kind: Kind): string {
  const s = props.schedule;
  return (s && (kind === "success" ? s.ping_success_hint : s.ping_failure_hint)) ?? "";
}

function pingValue(kind: Kind): string | null | undefined {
  const p = ping.value[kind];
  if (p.mode === "remove") return null;
  if (p.mode === "keep") return undefined;
  return p.value.trim() ? p.value.trim() : isSet(kind) ? undefined : null;
}

async function save() {
  error.value = "";
  if (timeError.value || daysError.value) return;
  saving.value = true;
  try {
    let result: ScheduleDetail;
    const s = props.schedule;
    if (!s) {
      result = await schedulesApi.create({
        name: name.value,
        time: time.value,
        weekdays: days.value,
        time_zone: zone.value || null,
        enabled: enabled.value,
        stack_ids: order.value,
        ping_success_url: pingValue("success") ?? null,
        ping_failure_url: pingValue("failure") ?? null,
      });
    } else {
      const patch: SchedulePatch = {};
      if (name.value !== s.name) patch.name = name.value;
      if (time.value !== s.time) patch.time = time.value;
      if (days.value.join() !== s.weekdays.join()) patch.weekdays = days.value;
      if (zone.value !== s.time_zone) patch.time_zone = zone.value;
      if (enabled.value !== s.enabled) patch.enabled = enabled.value;
      for (const kind of KINDS) {
        const value = pingValue(kind);
        if (value === undefined || (value === null && !isSet(kind))) continue;
        if (kind === "success") patch.ping_success_url = value;
        else patch.ping_failure_url = value;
      }
      const itemsChanged = order.value.join() !== s.items.map((i) => i.stack_id).join();
      // Disabling first lets an emptied round save; filling first lets an empty one be enabled.
      if (itemsChanged && enabled.value) await schedulesApi.setItems(s.id, order.value);
      result = Object.keys(patch).length ? await schedulesApi.update(s.id, patch) : await schedulesApi.get(s.id);
      if (itemsChanged && !enabled.value) result = await schedulesApi.setItems(s.id, order.value);
    }
    emit("saved", result);
    open.value = false;
  } catch (err) {
    error.value = t(scheduleErrorKey(err));
  } finally {
    saving.value = false;
  }
}
</script>

<template>
  <UiDialog
    v-model:open="open"
    wide
    :title="schedule ? t('schedules.editor.titleEdit') : t('schedules.editor.titleNew')"
    :description="t('schedules.editor.description')"
  >
    <form class="space-y-5" data-testid="schedule-editor" @submit.prevent="save">
      <UiInput v-model="name" :label="t('schedules.editor.name')" maxlength="100" required data-testid="editor-name" />

      <div class="grid gap-4 sm:grid-cols-2">
        <UiInput
          v-model="time"
          :label="t('schedules.editor.time')"
          :hint="t('schedules.editor.timeHint')"
          :error="timeError"
          inputmode="numeric"
          maxlength="5"
          data-testid="editor-time"
        />
        <div class="space-y-1.5">
          <label for="editor-zone-filter" class="block text-sm font-medium">{{ t("schedules.editor.zone") }}</label>
          <input
            id="editor-zone-filter"
            v-model="zoneFilter"
            type="search"
            :placeholder="t('schedules.editor.zoneSearch')"
            :aria-label="t('schedules.editor.zoneSearch')"
            class="w-full rounded-lg border border-zinc-300 bg-white px-3 py-1.5 text-sm dark:border-zinc-700 dark:bg-zinc-950"
            data-testid="editor-zone-filter"
          />
          <select
            v-model="zone"
            :aria-label="t('schedules.editor.zone')"
            class="w-full rounded-lg border border-zinc-300 bg-white px-3 py-2 text-sm dark:border-zinc-700 dark:bg-zinc-950"
            data-testid="editor-zone"
          >
            <option v-for="z in zones" :key="z" :value="z">{{ zoneLabel(z) }}</option>
          </select>
        </div>
      </div>

      <fieldset class="space-y-2">
        <legend class="text-sm font-medium">{{ t("schedules.editor.days") }}</legend>
        <div class="flex flex-wrap gap-2">
          <label
            v-for="day in ALL_DAYS"
            :key="day"
            class="inline-flex items-center gap-1.5 rounded-lg border border-zinc-300 px-2.5 py-1 text-sm dark:border-zinc-700"
          >
            <input type="checkbox" :checked="days.includes(day)" :data-testid="`editor-day-${day}`" @change="toggleDay(day)" />
            {{ dayName(day, locale, "long") }}
          </label>
        </div>
        <div class="flex flex-wrap gap-2">
          <UiButton size="sm" variant="secondary" data-testid="editor-every-day" @click="days = [...ALL_DAYS]">
            {{ t("schedules.editor.everyDay") }}
          </UiButton>
          <UiButton size="sm" variant="secondary" data-testid="editor-work-days" @click="days = [...WORK_DAYS]">
            {{ t("schedules.editor.workDays") }}
          </UiButton>
        </div>
        <p v-if="daysError" class="text-sm text-red-700 dark:text-red-300" role="alert">{{ daysError }}</p>
      </fieldset>

      <section class="space-y-2" aria-labelledby="editor-preview-title">
        <h3 id="editor-preview-title" class="text-sm font-medium">{{ t("schedules.editor.preview") }}</h3>
        <p v-if="!preview.length" class="text-sm text-zinc-600 dark:text-zinc-400">{{ t("schedules.editor.previewNone") }}</p>
        <ul v-else class="space-y-1 text-sm" data-testid="editor-preview">
          <li v-for="run in preview" :key="run.at">
            {{ formatInZone(run.at, zone, locale) }}
            <span v-if="run.shifted || run.repeated" class="block text-amber-800 dark:text-amber-300" data-testid="editor-preview-note">
              {{ previewNote(run) }}
            </span>
          </li>
        </ul>
      </section>

      <section class="space-y-2" aria-labelledby="editor-stacks-title">
        <h3 id="editor-stacks-title" class="text-sm font-medium">{{ t("schedules.editor.stacks") }}</h3>
        <p class="text-sm text-zinc-600 dark:text-zinc-400">{{ t("schedules.editor.stacksHint") }}</p>
        <p v-if="!order.length" class="text-sm text-zinc-600 dark:text-zinc-400" data-testid="editor-no-stacks">
          {{ t("schedules.editor.noStacks") }}
        </p>
        <ol v-else class="divide-y divide-zinc-200 rounded-lg border border-zinc-200 dark:divide-zinc-800 dark:border-zinc-800" data-testid="editor-order">
          <li v-for="(id, index) in order" :key="id" class="flex items-center gap-2 px-3 py-1.5 text-sm" :data-testid="`editor-item-${index}`">
            <span class="w-6 text-zinc-500">{{ index + 1 }}.</span>
            <span class="font-medium">{{ stackName(id) }}</span>
            <span class="text-zinc-500">{{ t("schedules.editor.node", { node: nodeName(id) }) }}</span>
            <span class="ml-auto flex gap-1">
              <UiButton size="sm" variant="ghost" :disabled="index === 0" :aria-label="t('schedules.editor.up', { name: stackName(id) })" @click="move(index, -1)">
                <ArrowUp class="size-4" aria-hidden="true" />
              </UiButton>
              <UiButton
                size="sm"
                variant="ghost"
                :disabled="index === order.length - 1"
                :aria-label="t('schedules.editor.down', { name: stackName(id) })"
                :data-testid="`editor-down-${index}`"
                @click="move(index, 1)"
              >
                <ArrowDown class="size-4" aria-hidden="true" />
              </UiButton>
              <UiButton size="sm" variant="ghost" :aria-label="t('schedules.editor.remove', { name: stackName(id) })" @click="remove(index)">
                <Trash2 class="size-4" aria-hidden="true" />
              </UiButton>
            </span>
          </li>
        </ol>
        <div class="flex gap-2">
          <select
            v-model="pick"
            :aria-label="t('schedules.editor.addStack')"
            class="min-w-0 flex-1 rounded-lg border border-zinc-300 bg-white px-3 py-2 text-sm dark:border-zinc-700 dark:bg-zinc-950"
            data-testid="editor-pick"
          >
            <option value="">{{ t("schedules.editor.addStackPlaceholder") }}</option>
            <optgroup v-for="[node, list] in groups" :key="node" :label="t('schedules.editor.node', { node })">
              <option v-for="s in list" :key="s.id" :value="s.id">{{ s.name }}</option>
            </optgroup>
          </select>
          <UiButton variant="secondary" :disabled="!pick" data-testid="editor-add" @click="add">{{ t("schedules.editor.addStack") }}</UiButton>
        </div>
      </section>

      <section class="space-y-3" aria-labelledby="editor-ping-title">
        <h3 id="editor-ping-title" class="text-sm font-medium">{{ t("schedules.editor.pingTitle") }}</h3>
        <p class="text-sm text-zinc-600 dark:text-zinc-400">{{ t("schedules.editor.pingHelp") }}</p>
        <div v-for="kind in KINDS" :key="kind" class="space-y-1.5" :data-testid="`editor-ping-${kind}`">
          <template v-if="isSet(kind) && ping[kind].mode !== 'replace'">
            <p class="text-sm">
              <span class="font-medium">{{ kind === "success" ? t("schedules.editor.pingSuccess") : t("schedules.editor.pingFailure") }}:</span>
              {{ ping[kind].mode === "remove" ? t("schedules.editor.pingRemoved") : t("schedules.editor.pingSet", { hint: hintOf(kind) }) }}
            </p>
            <div class="flex gap-2">
              <UiButton size="sm" variant="secondary" :data-testid="`editor-ping-${kind}-replace`" @click="ping[kind].mode = 'replace'">
                {{ t("schedules.editor.pingReplace") }}
              </UiButton>
              <UiButton
                v-if="ping[kind].mode === 'keep'"
                size="sm"
                variant="secondary"
                :data-testid="`editor-ping-${kind}-remove`"
                @click="ping[kind].mode = 'remove'"
              >
                {{ t("schedules.editor.pingRemove") }}
              </UiButton>
              <UiButton v-else size="sm" variant="secondary" @click="ping[kind].mode = 'keep'">{{ t("schedules.editor.pingKeep") }}</UiButton>
            </div>
          </template>
          <UiInput
            v-else
            v-model="ping[kind].value"
            type="url"
            autocomplete="off"
            :label="kind === 'success' ? t('schedules.editor.pingSuccess') : t('schedules.editor.pingFailure')"
            :placeholder="t('schedules.editor.pingPlaceholder')"
            :data-testid="`editor-ping-${kind}-input`"
          />
        </div>
      </section>

      <label class="flex items-start gap-2 text-sm">
        <input v-model="enabled" type="checkbox" class="mt-1" data-testid="editor-enabled" />
        <span>
          <span class="font-medium">{{ t("schedules.editor.enabled") }}</span>
          <span class="block text-zinc-600 dark:text-zinc-400">{{ t("schedules.editor.enabledHint") }}</span>
        </span>
      </label>

      <UiAlert v-if="error" variant="error" data-testid="editor-error">{{ error }}</UiAlert>
      <div class="flex justify-end gap-2">
        <UiButton variant="secondary" @click="open = false">{{ t("schedules.editor.cancel") }}</UiButton>
        <UiButton type="submit" :loading="saving" data-testid="editor-save">
          {{ schedule ? t("schedules.editor.save") : t("schedules.editor.create") }}
        </UiButton>
      </div>
    </form>
  </UiDialog>
</template>
