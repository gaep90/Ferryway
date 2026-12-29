<script setup lang="ts">
import { LogIn } from "@lucide/vue";
import { onMounted, reactive, ref } from "vue";
import { useI18n } from "vue-i18n";
import { oidcApi } from "@/api/endpoints";
import type { OidcSettings } from "@/api/types";
import StepUpDialog from "@/components/StepUpDialog.vue";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiButton from "@/components/ui/UiButton.vue";
import UiInput from "@/components/ui/UiInput.vue";
import UiSwitch from "@/components/ui/UiSwitch.vue";
import { errorKey } from "@/lib/errors";

/** Settings → Sign-in with OIDC (phase 3), administrators only. The central asks the provider
 * before it saves. The client secret is typed, never shown. */
const { t } = useI18n();

const loaded = ref(false);
const saved = ref(false);
const error = ref("");
const message = ref("");
const asking = ref(false);
const form = reactive({ name: "", issuer: "", client_id: "", client_secret: "", ca_pem: "", enabled: true, create_users: true });
const missing = reactive({ name: "", issuer: "", client_id: "", client_secret: "" });
const returnAddress = `${window.location.origin}/login/oidc`;

function show(found: OidcSettings) {
  Object.assign(form, { ...found, ca_pem: found.ca_pem ?? "", client_secret: "" });
  saved.value = true;
}

onMounted(async () => {
  try {
    const found = await oidcApi.settings();
    if (found) show(found);
    loaded.value = true;
  } catch (err) {
    error.value = t(errorKey(err));
  }
});

function ask() {
  message.value = "";
  const need = (value: string) => (value.trim() ? "" : t("errors.required"));
  missing.name = need(form.name);
  missing.issuer = need(form.issuer);
  missing.client_id = need(form.client_id);
  missing.client_secret = saved.value ? "" : need(form.client_secret);
  if (Object.values(missing).some(Boolean)) return;
  asking.value = true;
}

async function save(code: string) {
  show(
    await oidcApi.save(
      { ...form, client_secret: form.client_secret || null, ca_pem: form.ca_pem.trim() || null },
      code,
    ),
  );
}
</script>

<template>
  <section
    class="space-y-4 rounded-xl border border-border bg-card p-5"
    aria-labelledby="oidc-settings-title"
    data-testid="oidc-settings"
  >
    <div>
      <h2 id="oidc-settings-title" class="flex items-center gap-2 text-lg font-semibold">
        <LogIn class="size-5 text-muted-foreground" aria-hidden="true" />
        {{ t("settings.oidc.title") }}
      </h2>
      <p class="mt-1 text-sm text-muted-foreground">{{ t("settings.oidc.intro") }}</p>
      <p class="mt-1 text-sm break-words text-muted-foreground">
        {{ t("settings.oidc.returnAddress") }} <code class="font-mono select-all">{{ returnAddress }}</code>
      </p>
    </div>
    <UiAlert v-if="error" variant="error">{{ error }}</UiAlert>
    <UiAlert v-if="message" variant="success" data-testid="oidc-saved">{{ message }}</UiAlert>
    <form v-if="loaded" class="max-w-xl space-y-4" novalidate @submit.prevent="ask">
      <div class="flex items-center gap-3 text-sm font-medium">
        <span>{{ t("settings.oidc.enabled") }}</span>
        <UiSwitch
          :checked="form.enabled"
          :label="t('settings.oidc.enabled')"
          :on-text="t('settings.oidc.on')"
          :off-text="t('settings.oidc.off')"
          data-testid="oidc-enabled"
          @change="form.enabled = $event"
        />
      </div>
      <div class="space-y-1 text-sm">
        <div class="flex items-center gap-3 font-medium">
          <span>{{ t("settings.oidc.createUsers") }}</span>
          <UiSwitch
            :checked="form.create_users"
            :label="t('settings.oidc.createUsers')"
            :on-text="t('settings.oidc.on')"
            :off-text="t('settings.oidc.off')"
            data-testid="oidc-create-users"
            @change="form.create_users = $event"
          />
        </div>
        <p class="text-muted-foreground">{{ t("settings.oidc.createUsersHint") }}</p>
      </div>
      <UiInput v-model="form.name" :label="t('settings.oidc.name')" :hint="t('settings.oidc.nameHint')" :error="missing.name" maxlength="64" data-testid="oidc-name" />
      <UiInput v-model="form.issuer" type="url" :label="t('settings.oidc.issuer')" :hint="t('settings.oidc.issuerHint')" :error="missing.issuer" spellcheck="false" data-testid="oidc-issuer" />
      <UiInput v-model="form.client_id" :label="t('settings.oidc.clientId')" :error="missing.client_id" autocomplete="off" spellcheck="false" data-testid="oidc-client-id" />
      <UiInput
        v-model="form.client_secret"
        type="password"
        :label="t('settings.oidc.clientSecret')"
        :hint="saved ? t('settings.oidc.secretKept') : ''"
        :error="missing.client_secret"
        autocomplete="off"
        data-testid="oidc-client-secret"
      />
      <label class="block space-y-1 text-sm">
        <span class="font-medium">{{ t("settings.oidc.ca") }}</span>
        <textarea
          v-model="form.ca_pem"
          rows="3"
          spellcheck="false"
          class="w-full rounded-md border border-input bg-background px-3 py-2 font-mono text-xs"
          data-testid="oidc-ca"
        />
        <span class="block text-muted-foreground">{{ t("settings.oidc.caHint") }}</span>
      </label>
      <UiButton type="submit" data-testid="oidc-save">{{ t("common.save") }}</UiButton>
    </form>
    <StepUpDialog
      v-model:open="asking"
      :summary="t(form.enabled ? 'settings.oidc.summaryOn' : 'settings.oidc.summaryOff', { name: form.name })"
      :action="save"
      :confirm-label="t('common.save')"
      @done="message = t('settings.oidc.saved')"
    />
  </section>
</template>
