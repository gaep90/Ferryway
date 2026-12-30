<script setup lang="ts">
import { KeyRound } from "@lucide/vue";
import { onMounted, reactive, ref, watch } from "vue";
import { useI18n } from "vue-i18n";
import { apiTokensApi } from "@/api/endpoints";
import type { ApiToken } from "@/api/types";
import StepUpDialog from "@/components/StepUpDialog.vue";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiBadge from "@/components/ui/UiBadge.vue";
import UiButton from "@/components/ui/UiButton.vue";
import UiInput from "@/components/ui/UiInput.vue";
import UiSelect from "@/components/ui/UiSelect.vue";
import { useLocale } from "@/i18n";
import { errorKey } from "@/lib/errors";
import { formatDateTime } from "@/lib/format";

/** Settings → API tokens (phase 3), administrators only. The token is shown once, after the
 * creation, and dropped when the page is left. */
const { t } = useI18n();
const { locale } = useLocale();

const tokens = ref<ApiToken[]>([]);
const loaded = ref(false);
const error = ref("");
const message = ref("");
const shown = ref("");
const draft = reactive({ name: "", days: "90", error: "" });
const stepUp = reactive({
  open: false,
  summary: "",
  label: "",
  danger: false,
  action: async (_code: string): Promise<void> => {},
});

async function load() {
  error.value = "";
  try {
    tokens.value = await apiTokensApi.list();
    loaded.value = true;
  } catch (err) {
    error.value = t(errorKey(err));
  }
}
onMounted(load);

const expiries = () => [
  ...["30", "90", "365"].map((n) => ({ value: n, label: t("settings.tokens.days", { n }) })),
  { value: "never", label: t("settings.tokens.never") },
];

watch(
  () => draft.name,
  () => (draft.error = ""),
);

function askCreate() {
  const name = draft.name.trim();
  if (!name) {
    draft.error = t("errors.required");
    return;
  }
  const days = draft.days === "never" ? null : Number(draft.days);
  shown.value = message.value = "";
  Object.assign(stepUp, {
    open: true,
    danger: false,
    summary: t("settings.tokens.createSummary", { name }),
    label: t("settings.tokens.create"),
    action: async (code: string) => {
      shown.value = (await apiTokensApi.create({ name, expires_in_days: days }, code)).token;
      draft.name = "";
    },
  });
}

function askRevoke(token: ApiToken) {
  shown.value = message.value = "";
  Object.assign(stepUp, {
    open: true,
    danger: true,
    summary: t("settings.tokens.revokeSummary", { name: token.name }),
    label: t("settings.tokens.revoke"),
    action: async (code: string) => {
      await apiTokensApi.revoke(token.id, code);
      message.value = t("settings.tokens.revoked", { name: token.name });
    },
  });
}
</script>

<template>
  <section
    class="space-y-4 rounded-xl border border-border bg-card p-5"
    aria-labelledby="api-tokens-title"
    data-testid="api-tokens"
  >
    <div>
      <h2 id="api-tokens-title" class="flex items-center gap-2 text-lg font-semibold">
        <KeyRound class="size-5 text-muted-foreground" aria-hidden="true" />
        {{ t("settings.tokens.title") }}
      </h2>
      <p class="mt-1 text-sm text-muted-foreground">{{ t("settings.tokens.intro") }}</p>
    </div>
    <UiAlert v-if="error" variant="error">{{ error }}</UiAlert>
    <UiAlert v-if="message" variant="success">{{ message }}</UiAlert>
    <UiAlert v-if="shown" variant="success" data-testid="api-token-shown">
      <p>{{ t("settings.tokens.once") }}</p>
      <code class="mt-2 block font-mono text-sm break-all select-all">{{ shown }}</code>
    </UiAlert>

    <form class="flex flex-wrap items-start gap-3" novalidate @submit.prevent="askCreate">
      <UiInput
        v-model="draft.name"
        class="min-w-56 flex-1"
        :label="t('settings.tokens.name')"
        :error="draft.error"
        maxlength="64"
        autocomplete="off"
        data-testid="api-token-name"
      />
      <UiSelect v-model="draft.days" :label="t('settings.tokens.expiry')" :options="expiries()" data-testid="api-token-expiry" />
      <UiButton type="submit" class="self-end" data-testid="api-token-create">{{ t("settings.tokens.create") }}</UiButton>
    </form>

    <p v-if="loaded && !tokens.length" class="text-sm text-muted-foreground">{{ t("settings.tokens.empty") }}</p>
    <ul v-else class="divide-y divide-border">
      <li v-for="token in tokens" :key="token.id" class="flex flex-wrap items-center justify-between gap-3 py-3 text-sm">
        <div class="min-w-0">
          <p class="font-medium break-words">
            {{ token.name }}
            <UiBadge class="ml-1" :tone="token.state === 'active' ? 'success' : 'neutral'">{{
              t(`settings.tokens.states.${token.state}`)
            }}</UiBadge>
          </p>
          <p class="text-muted-foreground">
            {{ t("settings.tokens.by", { user: token.created_by, time: formatDateTime(token.created_at, locale) }) }}
            {{
              token.expires_at
                ? t("settings.tokens.until", { time: formatDateTime(token.expires_at, locale) })
                : t("settings.tokens.noExpiry")
            }}
            {{
              token.last_used_at
                ? t("settings.tokens.used", { time: formatDateTime(token.last_used_at, locale) })
                : t("settings.tokens.unused")
            }}
          </p>
        </div>
        <UiButton
          v-if="token.state !== 'revoked'"
          variant="secondary"
          size="sm"
          :aria-label="t('settings.tokens.revokeNamed', { name: token.name })"
          :data-testid="`api-token-revoke-${token.name}`"
          @click="askRevoke(token)"
          >{{ t("settings.tokens.revoke") }}</UiButton
        >
      </li>
    </ul>

    <StepUpDialog
      v-model:open="stepUp.open"
      :summary="stepUp.summary"
      :action="stepUp.action"
      :confirm-label="stepUp.label"
      :danger="stepUp.danger"
      @done="load"
    />
  </section>
</template>
