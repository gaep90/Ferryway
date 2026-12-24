<script setup lang="ts">
import { ArrowDown, ArrowLeft, ArrowUp } from "@lucide/vue";
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { useI18n } from "vue-i18n";
import { type Overview, overviewApi } from "@/api/overview";
import type { OverviewColumn, OverviewPrefs, OverviewSection } from "@/api/types";
import OverviewBody from "@/components/overview/OverviewBody.vue";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiButton from "@/components/ui/UiButton.vue";
import { errorKey } from "@/lib/errors";
import { COLUMNS, DAY_CHOICES, initialPrefs, VIEWS } from "@/lib/overview";
import { useAuthStore } from "@/stores/auth";

/** The user's own settings of the Overview: view, options of the view, sections. Each change is
 * saved on the account at once; the preview shows it on the user's real data. */
const { t } = useI18n();
const auth = useAuthStore();

const prefs = computed(() => auth.overview);
const status = ref("");
const saveError = ref("");
/** What the reset replaced, until the next change. */
const before = ref<OverviewPrefs | null>(null);

async function save(next: OverviewPrefs, done = "saved") {
  saveError.value = "";
  status.value = "";
  try {
    await auth.setOverview(next);
    status.value = t(`overviewSettings.status.${done}`);
  } catch (err) {
    before.value = null;
    saveError.value = t(errorKey(err));
  }
}
function change(part: Partial<OverviewPrefs>) {
  before.value = null;
  void save({ ...prefs.value, ...part });
}
function toggleColumn(column: OverviewColumn) {
  const has = prefs.value.columns.includes(column);
  change({ columns: COLUMNS.filter((c) => (c === column ? !has : prefs.value.columns.includes(c))) });
}
function toggleSection(section: OverviewSection) {
  const hidden = prefs.value.hidden;
  change({ hidden: hidden.includes(section) ? hidden.filter((s) => s !== section) : [...hidden, section] });
}
async function move(section: OverviewSection, by: 1 | -1) {
  const sections = [...prefs.value.sections];
  const from = sections.indexOf(section);
  const to = from + by;
  if (to < 0 || to >= sections.length) return;
  [sections[from], sections[to]] = [sections[to]!, sections[from]!];
  change({ sections });
  await nextTick();
  // At either end the button pressed is off: the focus goes to the other one of the same row.
  const own = document.getElementById(`move-${section}-${by}`) as HTMLButtonElement | null;
  (own?.disabled ? document.getElementById(`move-${section}-${-by}`) : own)?.focus();
}
function reset() {
  before.value = prefs.value;
  void save(initialPrefs(), "reset");
}
function undoReset() {
  const old = before.value;
  before.value = null;
  if (old) void save(old);
}

// Preview: the page as it is now, drawn at desktop width and scaled down. Only on wide screens.
const PREVIEW_WIDTH = 1152;
const data = ref<Overview | null>(null);
const now = ref(Date.now());
const frame = ref<HTMLElement | null>(null);
const page = ref<HTMLElement | null>(null);
const scale = ref(0.5);
const height = ref(0);
function fit() {
  if (!frame.value || !page.value || !frame.value.clientWidth) return;
  scale.value = frame.value.clientWidth / PREVIEW_WIDTH;
  height.value = page.value.offsetHeight * scale.value;
}
let observer: ResizeObserver | null = null;
onMounted(async () => {
  try {
    data.value = await overviewApi.get({});
    now.value = Date.now();
  } catch {
    // Without a preview the settings still work.
  }
  await nextTick();
  if (typeof ResizeObserver !== "undefined" && frame.value && page.value) {
    observer = new ResizeObserver(fit);
    observer.observe(frame.value);
    observer.observe(page.value);
  }
  fit();
});
onBeforeUnmount(() => observer?.disconnect());
watch(prefs, () => void nextTick(fit));

const segment =
  "relative cursor-pointer rounded-md px-3 py-2 text-sm font-medium text-muted-foreground has-checked:bg-card has-checked:text-foreground has-checked:ring-1 has-checked:ring-input has-focus-visible:outline-2 has-focus-visible:outline-offset-2 has-focus-visible:outline-ring";
const hiddenRadio = "absolute inset-0 size-full cursor-pointer opacity-0";
</script>

<template>
  <div class="grid items-start gap-10 lg:grid-cols-[minmax(0,28rem)_minmax(0,1fr)]" data-testid="overview-settings">
    <div>
      <RouterLink :to="{ name: 'overview' }" class="inline-flex min-h-10 items-center gap-1.5 text-sm font-medium text-primary hover:underline">
        <ArrowLeft class="size-4" aria-hidden="true" />{{ t("overviewSettings.back") }}
      </RouterLink>
      <h1 class="mt-1 text-2xl font-medium">{{ t("overviewSettings.title") }}</h1>
      <p class="mt-1.5 text-sm text-muted-foreground">{{ t("overviewSettings.intro") }}</p>

      <UiAlert v-if="saveError" class="mt-4" variant="error" :title="t('overviewSettings.notSaved')">{{ saveError }}</UiAlert>

      <fieldset class="mt-6">
        <legend class="mb-2 font-semibold">{{ t("overviewSettings.view") }}</legend>
        <div class="space-y-2">
          <label
            v-for="v in VIEWS"
            :key="v"
            class="relative block cursor-pointer rounded-xl border border-border bg-card px-4 py-3 has-checked:border-primary has-checked:ring-1 has-checked:ring-primary has-focus-visible:outline-2 has-focus-visible:outline-offset-2 has-focus-visible:outline-ring"
          >
            <span class="flex items-start gap-3">
              <input
                type="radio"
                name="overview-view"
                class="mt-1 size-4 accent-primary"
                :value="v"
                :checked="prefs.view === v"
                :data-testid="`overview-view-${v}`"
                @change="change({ view: v })"
              />
              <span>
                <span class="block font-semibold">{{ t(`overviewSettings.views.${v}.name`) }}</span>
                <span class="block text-sm text-muted-foreground">{{ t(`overviewSettings.views.${v}.text`) }}</span>
              </span>
            </span>
          </label>
        </div>
      </fieldset>

      <template v-if="prefs.view === 'table'">
        <fieldset class="mt-6 flex flex-wrap items-center justify-between gap-2">
          <legend class="float-left mr-auto font-semibold">{{ t("overviewSettings.density.label") }}</legend>
          <div class="inline-flex rounded-lg bg-accent p-1">
            <label v-for="d in ['comfortable', 'compact'] as const" :key="d" :class="segment">
              <input type="radio" name="overview-density" :class="hiddenRadio" :value="d" :checked="prefs.density === d" @change="change({ density: d })" />
              {{ t(`overviewSettings.density.${d}`) }}
            </label>
          </div>
        </fieldset>
        <fieldset class="mt-4 flex flex-wrap items-center justify-between gap-2">
          <legend class="float-left mr-auto font-semibold">{{ t("overviewSettings.grouping.label") }}</legend>
          <div class="inline-flex rounded-lg bg-accent p-1">
            <label v-for="g in ['node', 'problems'] as const" :key="g" :class="segment">
              <input
                type="radio"
                name="overview-grouping"
                :class="hiddenRadio"
                :value="g"
                :checked="prefs.grouping === g"
                :data-testid="`overview-grouping-${g}`"
                @change="change({ grouping: g })"
              />
              {{ t(`overviewSettings.grouping.${g}`) }}
            </label>
          </div>
        </fieldset>
        <fieldset class="mt-6">
          <legend class="mb-1 font-semibold">{{ t("overviewSettings.columns") }}</legend>
          <p class="text-sm text-muted-foreground">{{ t("overviewSettings.columnsHint") }}</p>
          <label v-for="c in COLUMNS" :key="c" class="flex min-h-11 cursor-pointer items-center gap-3 border-b border-border text-sm last:border-b-0">
            <input
              type="checkbox"
              class="size-4 accent-primary"
              :checked="prefs.columns.includes(c)"
              :data-testid="`overview-column-${c}`"
              @change="toggleColumn(c)"
            />
            {{ t(`overview.columns.${c}`) }}
          </label>
        </fieldset>
      </template>

      <fieldset v-if="prefs.view === 'calendar'" class="mt-6 flex flex-wrap items-center justify-between gap-2">
        <legend class="float-left mr-auto font-semibold">{{ t("overviewSettings.days.label") }}</legend>
        <div class="inline-flex rounded-lg bg-accent p-1">
          <label v-for="d in DAY_CHOICES" :key="d" :class="segment">
            <input
              type="radio"
              name="overview-days"
              :class="hiddenRadio"
              :value="d"
              :checked="prefs.days === d"
              :data-testid="`overview-days-${d}`"
              @change="change({ days: d })"
            />
            {{ t("overviewSettings.days.value", { n: d }) }}
          </label>
        </div>
        <p class="w-full text-sm text-muted-foreground sm:hidden">{{ t("overviewSettings.days.narrow") }}</p>
      </fieldset>

      <fieldset class="mt-6">
        <legend class="mb-1 font-semibold">{{ t("overviewSettings.sections") }}</legend>
        <ul class="divide-y divide-border">
          <li v-for="(s, i) in prefs.sections" :key="s" class="flex min-h-11 items-center gap-1" :data-testid="`overview-section-${s}`">
            <label class="flex min-h-11 flex-1 cursor-pointer items-center gap-3 text-sm has-disabled:cursor-default">
              <input
                type="checkbox"
                class="size-4 accent-primary"
                :checked="s === 'stacks' || !prefs.hidden.includes(s)"
                :disabled="s === 'stacks'"
                @change="toggleSection(s)"
              />
              {{ t(`overview.sections.${s}`) }}
            </label>
            <button
              v-for="by in [-1, 1] as const"
              :id="`move-${s}-${by}`"
              :key="by"
              type="button"
              class="inline-flex size-10 items-center justify-center rounded-lg text-muted-foreground hover:bg-accent hover:text-foreground disabled:opacity-35"
              :disabled="by === -1 ? i === 0 : i === prefs.sections.length - 1"
              :aria-label="t(by === -1 ? 'overviewSettings.moveUp' : 'overviewSettings.moveDown', { section: t(`overview.sections.${s}`) })"
              @click="move(s, by)"
            >
              <component :is="by === -1 ? ArrowUp : ArrowDown" class="size-4" aria-hidden="true" />
            </button>
          </li>
        </ul>
      </fieldset>

      <div class="mt-6 flex flex-wrap items-center justify-between gap-3 border-t border-border pt-4">
        <p role="status" class="text-sm text-muted-foreground" data-testid="overview-settings-status">{{ status || t("overviewSettings.status.auto") }}</p>
        <UiButton v-if="before" variant="secondary" data-testid="overview-undo" @click="undoReset">{{ t("overviewSettings.undo") }}</UiButton>
        <UiButton v-else variant="secondary" data-testid="overview-reset" @click="reset">{{ t("overviewSettings.reset") }}</UiButton>
      </div>
    </div>

    <div v-if="data" class="sticky top-24 hidden lg:block" data-testid="overview-preview">
      <h2 class="mb-3 text-lg font-semibold">{{ t("overviewSettings.preview") }}</h2>
      <!-- A picture of the page: nothing in it can be reached or pressed. -->
      <div ref="frame" class="relative overflow-hidden rounded-xl border border-border bg-background" :style="{ height: height ? `${height}px` : undefined }" inert aria-hidden="true">
        <div ref="page" class="absolute top-0 left-0 origin-top-left p-6" :style="{ width: `${PREVIEW_WIDTH}px`, transform: `scale(${scale})` }">
          <OverviewBody :data="data" :prefs="prefs" :now="now" />
        </div>
      </div>
    </div>
  </div>
</template>
