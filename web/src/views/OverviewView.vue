<script setup lang="ts">
import { computed, ref } from "vue";
import { useI18n } from "vue-i18n";
import { useRouter } from "vue-router";
import { type Overview, overviewApi } from "@/api/overview";
import OverviewBody from "@/components/overview/OverviewBody.vue";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiButton from "@/components/ui/UiButton.vue";
import { useLocale } from "@/i18n";
import { errorKey } from "@/lib/errors";
import { formatDateTime, formatDayTime, formatNumber } from "@/lib/format";
import { type PollRun, usePolling } from "@/lib/polling";
import { useAuthStore } from "@/stores/auth";

/** The Overview (docs/dev/overview-views-design.md): the landing page after sign-in, every role.
 * Its view and sections are the user's choice, made in the user's settings. */
const OVERVIEW_POLL_MS = 30_000;
/** Names in the heading's sentence; the rest are counted. */
const NAMES = 3;

const { t } = useI18n();
const { locale } = useLocale();
const auth = useAuthStore();
const router = useRouter();

const data = ref<Overview | null>(null);
const loadError = ref("");
const now = ref(Date.now());

async function load(run: PollRun) {
  try {
    data.value = await overviewApi.get({ background: run.background });
    now.value = Date.now();
    loadError.value = "";
  } catch (err) {
    loadError.value = t(errorKey(err));
  }
}
const { refresh } = usePolling(load, OVERVIEW_POLL_MS);

const num = (n: number) => formatNumber(n, locale.value);

const heading = computed(() => {
  const d = data.value;
  if (!d) return t("overview.title");
  const scheduled = d.stacks.filter((s) => s.scheduled);
  if (d.stacks.length === 0) return t("overview.heading.empty");
  if (scheduled.length === 0) return t("overview.heading.unscheduled");
  const recent = scheduled.filter((s) => !s.without_recent_copy).length;
  if (recent === scheduled.length) return t("overview.heading.all");
  if (recent === 0) return t("overview.heading.none");
  const total = num(scheduled.length);
  return recent === 1 ? t("overview.heading.one", { total }) : t("overview.heading.some", { n: num(recent), total });
});

/** Nothing is scheduled yet: one invitation instead of a list of warnings. */
const invite = computed(() => !!data.value && data.value.stacks.length > 0 && data.value.stacks.every((s) => !s.scheduled));

const lead = computed(() => {
  const d = data.value;
  if (!d) return [];
  const out: string[] = [];
  const missing = d.stacks.filter((s) => s.without_recent_copy).map((s) => s.name);
  if (missing.length > 0) {
    const names = missing.slice(0, NAMES).join(", ");
    out.push(
      missing.length > NAMES
        ? t("overview.lead.missingMore", { names, n: num(missing.length - NAMES) })
        : t("overview.lead.missing", { names }),
    );
  }
  const loose = d.stacks.filter((s) => !s.scheduled).length;
  if (loose > 0 && !invite.value) out.push(t("overview.lead.noRound", { n: num(loose) }));
  const next = d.next_rounds[0];
  if (next) out.push(t("overview.lead.next", { name: next.name, at: formatDayTime(next.at, now.value, locale.value) }));
  return out;
});
</script>

<template>
  <div class="space-y-7" data-testid="overview-view">
    <div class="flex flex-wrap items-end justify-between gap-x-8 gap-y-2">
      <div class="min-w-0">
        <h1 class="text-2xl font-medium" data-testid="overview-heading">{{ heading }}</h1>
        <p v-if="lead.length" class="mt-1.5 max-w-[62ch] break-words text-muted-foreground" data-testid="overview-lead">{{ lead.join(" ") }}</p>
      </div>
      <p v-if="data" class="text-xs text-muted-foreground" data-testid="overview-updated">
        {{ t("overview.updated", { at: formatDateTime(data.generated_at, locale) }) }}
      </p>
    </div>

    <UiAlert v-if="loadError" variant="error" data-testid="overview-error">
      <p>{{ loadError }}</p>
      <UiButton class="mt-3" variant="secondary" size="sm" @click="refresh">{{ t("common.retry") }}</UiButton>
    </UiAlert>

    <p v-if="data === null && !loadError" role="status" class="text-sm text-muted-foreground">{{ t("common.loading") }}</p>

    <section v-if="invite" class="space-y-3 rounded-xl border border-border bg-card p-5" data-testid="overview-invite">
      <h2 class="text-lg font-semibold">{{ t("overview.invite.title") }}</h2>
      <p class="max-w-[62ch] text-sm text-muted-foreground">{{ auth.isAdmin ? t("overview.invite.text") : t("overview.invite.observer") }}</p>
      <UiButton v-if="auth.isAdmin" data-testid="overview-schedule" @click="router.push({ name: 'schedules', query: { new: '1' } })">
        {{ t("overview.invite.button") }}
      </UiButton>
    </section>

    <OverviewBody v-if="data" :data="data" :prefs="auth.overview" :now="now" />
  </div>
</template>
