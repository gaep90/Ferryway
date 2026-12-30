<script setup lang="ts">
import { Plus, Trash2 } from "@lucide/vue";
import { computed, reactive, ref, watch } from "vue";
import { useI18n } from "vue-i18n";
import {
  type AlertChannel,
  type AlertEventId,
  type BodyFormat,
  type ChannelInput,
  type ChannelKind,
  channelsApi,
  DEFAULT_BODY_TEMPLATE,
  MAIL_PORTS,
  type MailSecurity,
  SEVERITIES,
  type Severity,
  WEBHOOK_PLACEHOLDERS,
  type WebhookMethod,
} from "@/api/alerts";
import { ApiError } from "@/api/client";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiButton from "@/components/ui/UiButton.vue";
import UiDialog from "@/components/ui/UiDialog.vue";
import UiInput from "@/components/ui/UiInput.vue";
import UiSelect from "@/components/ui/UiSelect.vue";
import { languageName, SUPPORTED_LOCALES, useLocale } from "@/i18n";
import { apiErrorKey } from "@/lib/alerts";
import { errorKey } from "@/lib/errors";

/** Add or edit a channel. Secrets (token, URL, header values, signing secret) are never shown:
 * on edit an empty field keeps the stored value. */
const open = defineModel<boolean>("open", { required: true });
const props = defineProps<{ channel: AlertChannel | null; events: AlertEventId[] }>();
const emit = defineEmits<{ saved: [channel: AlertChannel] }>();
const { t } = useI18n();
const { locale } = useLocale();

interface HeaderRow {
  name: string;
  value: string;
  /** The header exists on the server: an empty value keeps it. */
  stored: boolean;
}

const form = reactive({
  kind: "telegram" as ChannelKind,
  name: "",
  enabled: true,
  language: "en",
  minSeverity: "medium" as Severity,
  allEvents: true,
  events: [] as AlertEventId[],
  token: "",
  chatId: "",
  apiUrl: "",
  url: "",
  method: "POST" as WebhookMethod,
  headers: [] as HeaderRow[],
  bodyFormat: "json" as BodyFormat,
  bodyTemplate: DEFAULT_BODY_TEMPLATE,
  hmacSecret: "",
  hmacRemove: false,
  mailHost: "",
  mailSecurity: "starttls" as MailSecurity,
  mailPort: String(MAIL_PORTS.starttls),
  mailUser: "",
  mailPassword: "",
  mailSender: "",
  mailRecipients: "",
});
const error = ref("");
const saving = ref(false);
const editing = computed(() => props.channel);

function reset() {
  const ch = props.channel;
  const s = ch?.summary ?? {};
  Object.assign(form, {
    kind: ch?.kind ?? "telegram",
    name: ch?.name ?? "",
    enabled: ch?.enabled ?? true,
    language: ch?.language ?? locale.value,
    minSeverity: ch?.min_severity ?? "medium",
    allEvents: !ch || ch.events === null,
    events: ch?.events ? [...ch.events] : [...props.events],
    token: "",
    chatId: s.chat_id ?? "",
    apiUrl: s.api_url && s.api_url !== "https://api.telegram.org" ? s.api_url : "",
    url: "",
    method: s.method ?? "POST",
    headers: (s.headers ?? []).map((name) => ({ name, value: "", stored: true })),
    bodyFormat: s.body_format ?? "json",
    bodyTemplate: s.body_template ?? DEFAULT_BODY_TEMPLATE,
    hmacSecret: "",
    hmacRemove: false,
    mailHost: s.host ?? "",
    mailSecurity: s.security ?? "starttls",
    mailPort: String(s.port ?? MAIL_PORTS.starttls),
    mailUser: s.username ?? "",
    mailPassword: "",
    mailSender: s.sender ?? "",
    mailRecipients: (s.recipients ?? []).join("\n"),
  });
  error.value = "";
}

watch(open, (value) => {
  if (value) reset();
  else {
    // Drop typed secrets as soon as the dialog closes.
    form.token = "";
    form.url = "";
    form.hmacSecret = "";
    form.mailPassword = "";
    form.headers = form.headers.map((h) => ({ ...h, value: "" }));
  }
});

const kindOptions = computed(() => [
  { value: "telegram", label: t("alerts.channels.kinds.telegram") },
  { value: "webhook", label: t("alerts.channels.kinds.webhook") },
  { value: "email", label: t("alerts.channels.kinds.email") },
]);
const securityOptions = computed(() =>
  (["starttls", "tls", "none"] as const).map((s) => ({ value: s, label: t(`alerts.channels.form.mailSecurities.${s}`) })),
);
/** The usual port follows the security, unless another one was typed. */
function pickSecurity(value: string) {
  const next = value as MailSecurity;
  if (form.mailPort === "" || form.mailPort === String(MAIL_PORTS[form.mailSecurity])) form.mailPort = String(MAIL_PORTS[next]);
  form.mailSecurity = next;
}
const languageOptions = computed(() => SUPPORTED_LOCALES.map((l) => ({ value: l, label: languageName(l) })));
const severityOptions = computed(() => SEVERITIES.map((s) => ({ value: s, label: t(`alerts.severities.${s}`) })));
const methodOptions = ["POST", "PUT", "PATCH", "GET"].map((m) => ({ value: m, label: m }));
const formatOptions = computed(() =>
  (["json", "form", "text"] as const).map((f) => ({ value: f, label: t(`alerts.channels.form.formats.${f}`) })),
);
const placeholderList = WEBHOOK_PLACEHOLDERS.map((p) => `{{${p}}}`).join(" ");

function addHeader() {
  form.headers.push({ name: "", value: "", stored: false });
}

function toggleEvent(id: AlertEventId, checked: boolean) {
  form.events = checked ? [...new Set([...form.events, id])] : form.events.filter((e) => e !== id);
}

function payload(): ChannelInput {
  const input: ChannelInput = {
    name: form.name.trim(),
    enabled: form.enabled,
    language: form.language,
    min_severity: form.minSeverity,
    events: form.allEvents ? null : form.events,
  };
  if (form.kind === "telegram") {
    input.telegram = {
      chat_id: form.chatId.trim(),
      ...(form.token ? { token: form.token.trim() } : {}),
      // Always sent: an empty field means the public Bot API server (omitted would keep the stored one).
      api_url: form.apiUrl.trim() || null,
    };
  } else if (form.kind === "email") {
    const login = form.mailSecurity !== "none" && form.mailUser.trim();
    input.email = {
      host: form.mailHost.trim(),
      port: Number(form.mailPort) || MAIL_PORTS[form.mailSecurity],
      security: form.mailSecurity,
      username: login || null,
      ...(login && form.mailPassword ? { password: form.mailPassword } : {}),
      sender: form.mailSender.trim(),
      recipients: form.mailRecipients.split(/[\s,;]+/).filter(Boolean),
    };
  } else {
    input.webhook = {
      method: form.method,
      body_format: form.bodyFormat,
      body_template: form.bodyTemplate,
      headers: form.headers
        .filter((h) => h.name.trim())
        .map((h) => (h.value || !h.stored ? { name: h.name.trim(), value: h.value } : { name: h.name.trim() })),
      ...(form.url ? { url: form.url.trim() } : {}),
      ...(form.hmacSecret ? { hmac_secret: form.hmacSecret } : {}),
      ...(form.hmacRemove ? { hmac_remove: true } : {}),
    };
  }
  return input;
}

async function submit() {
  error.value = "";
  saving.value = true;
  try {
    const saved = editing.value
      ? await channelsApi.update(editing.value.id, payload())
      : await channelsApi.create(form.kind, payload());
    open.value = false;
    emit("saved", saved);
  } catch (err) {
    const code = err instanceof ApiError ? err.code : null;
    error.value = t(apiErrorKey(code) ?? errorKey(err));
  } finally {
    saving.value = false;
  }
}

const title = computed(() =>
  editing.value ? t("alerts.channels.form.titleEdit", { name: editing.value.name }) : t("alerts.channels.form.titleNew"),
);
</script>

<template>
  <UiDialog v-model:open="open" :title="title" :description="t('alerts.channels.intro')" wide>
    <form class="space-y-4" novalidate data-testid="channel-form" @submit.prevent="submit">
      <div class="grid gap-4 sm:grid-cols-2">
        <UiSelect v-if="!editing" v-model="form.kind" :label="t('alerts.channels.form.kind')" :options="kindOptions" data-testid="channel-kind" />
        <UiInput v-model="form.name" :label="t('alerts.channels.form.name')" maxlength="64" autocomplete="off" data-testid="channel-name" />
        <UiSelect v-model="form.language" :label="t('alerts.channels.form.language')" :options="languageOptions" />
        <UiSelect v-model="form.minSeverity" :label="t('alerts.channels.form.minSeverity')" :options="severityOptions" data-testid="channel-severity" />
      </div>
      <label class="flex items-center gap-2 text-sm">
        <input v-model="form.enabled" type="checkbox" class="size-4 accent-primary" />
        {{ t("alerts.channels.form.enabled") }}
      </label>

      <fieldset class="space-y-2">
        <legend class="text-sm font-medium">{{ t("alerts.channels.form.events") }}</legend>
        <label class="flex items-center gap-2 text-sm">
          <input v-model="form.allEvents" type="radio" name="events-mode" :value="true" class="size-4 accent-primary" />
          {{ t("alerts.channels.form.eventsAll") }}
        </label>
        <label class="flex items-center gap-2 text-sm">
          <input v-model="form.allEvents" type="radio" name="events-mode" :value="false" class="size-4 accent-primary" data-testid="events-pick" />
          {{ t("alerts.channels.form.eventsPick") }}
        </label>
        <div v-if="!form.allEvents" class="grid gap-1 pl-6 sm:grid-cols-2">
          <label v-for="id in events" :key="id" class="flex items-start gap-2 text-sm">
            <input
              type="checkbox"
              class="mt-0.5 size-4 accent-primary"
              :checked="form.events.includes(id)"
              :data-testid="`event-${id}`"
              @change="toggleEvent(id, ($event.target as HTMLInputElement).checked)"
            />
            {{ t(`alerts.events.${id}.name`) }}
          </label>
        </div>
      </fieldset>

      <template v-if="form.kind === 'telegram'">
        <UiInput
          v-model="form.token"
          type="password"
          :label="t('alerts.channels.form.telegramToken')"
          :hint="editing?.summary.token_set ? `${t('alerts.channels.form.secretSet')}. ${t('alerts.channels.form.keepSecret')}` : t('alerts.channels.form.telegramTokenHint')"
          autocomplete="new-password"
          mono
          data-testid="telegram-token"
        />
        <UiInput
          v-model="form.chatId"
          :label="t('alerts.channels.form.telegramChat')"
          :hint="t('alerts.channels.form.telegramChatHint')"
          autocomplete="off"
          mono
          data-testid="telegram-chat"
        />
        <UiInput
          v-model="form.apiUrl"
          :label="t('alerts.channels.form.telegramApi')"
          :hint="t('alerts.channels.form.telegramApiHint')"
          placeholder="https://api.telegram.org"
          autocomplete="off"
          mono
        />
      </template>

      <template v-else-if="form.kind === 'email'">
        <div class="grid gap-4 sm:grid-cols-2">
          <UiInput v-model="form.mailHost" :label="t('alerts.channels.form.mailHost')" autocomplete="off" mono data-testid="mail-host" />
          <UiSelect
            :model-value="form.mailSecurity"
            :label="t('alerts.channels.form.mailSecurity')"
            :options="securityOptions"
            data-testid="mail-security"
            @update:model-value="pickSecurity"
          />
          <UiInput v-model="form.mailPort" :label="t('alerts.channels.form.mailPort')" inputmode="numeric" autocomplete="off" mono data-testid="mail-port" />
          <UiInput v-model="form.mailSender" type="email" :label="t('alerts.channels.form.mailSender')" autocomplete="off" data-testid="mail-sender" />
        </div>
        <div v-if="form.mailSecurity !== 'none'" class="grid gap-4 sm:grid-cols-2">
          <UiInput
            v-model="form.mailUser"
            :label="t('alerts.channels.form.mailUser')"
            :hint="t('alerts.channels.form.mailUserHint')"
            autocomplete="off"
            data-testid="mail-user"
          />
          <UiInput
            v-model="form.mailPassword"
            type="password"
            :label="t('alerts.channels.form.mailPassword')"
            :hint="editing?.summary.password_set ? `${t('alerts.channels.form.secretSet')}. ${t('alerts.channels.form.keepSecret')}` : ''"
            autocomplete="new-password"
            data-testid="mail-password"
          />
        </div>
        <p v-else class="text-sm text-muted-foreground">{{ t("alerts.channels.form.mailClear") }}</p>
        <div class="space-y-1">
          <label for="mail-recipients" class="block text-sm font-medium">{{ t("alerts.channels.form.mailRecipients") }}</label>
          <textarea
            id="mail-recipients"
            v-model="form.mailRecipients"
            rows="3"
            spellcheck="false"
            aria-describedby="mail-recipients-hint"
            class="block w-full rounded-lg border border-input bg-card px-3 py-2 text-sm"
            data-testid="mail-recipients"
          />
          <p id="mail-recipients-hint" class="text-xs text-muted-foreground">{{ t("alerts.channels.form.mailRecipientsHint") }}</p>
        </div>
      </template>

      <template v-else>
        <UiInput
          v-model="form.url"
          type="password"
          :label="t('alerts.channels.form.url')"
          :hint="editing?.summary.url_hint ? `${t('alerts.channels.form.urlSaved', { url: editing.summary.url_hint })}. ${t('alerts.channels.form.keepSecret')}` : t('alerts.channels.form.urlHint')"
          autocomplete="new-password"
          mono
          data-testid="webhook-url"
        />
        <div class="grid gap-4 sm:grid-cols-2">
          <UiSelect v-model="form.method" :label="t('alerts.channels.form.method')" :options="methodOptions" data-testid="webhook-method" />
          <UiSelect v-if="form.method !== 'GET'" v-model="form.bodyFormat" :label="t('alerts.channels.form.bodyFormat')" :options="formatOptions" />
        </div>
        <fieldset class="space-y-2">
          <legend class="text-sm font-medium">{{ t("alerts.channels.form.headers") }}</legend>
          <div v-for="(h, i) in form.headers" :key="i" class="flex flex-wrap items-end gap-2" data-testid="header-row">
            <UiInput v-model="h.name" class="w-48" :label="t('alerts.channels.form.headerName')" autocomplete="off" mono />
            <UiInput
              v-model="h.value"
              class="w-60"
              type="password"
              :label="t('alerts.channels.form.headerValue')"
              :hint="h.stored ? t('alerts.channels.form.headerValueKept') : ''"
              autocomplete="new-password"
              mono
            />
            <UiButton
              variant="ghost"
              size="sm"
              :aria-label="t('alerts.channels.form.headerRemove', { name: h.name })"
              @click="form.headers.splice(i, 1)"
            >
              <Trash2 class="size-4" aria-hidden="true" />
            </UiButton>
          </div>
          <UiButton variant="secondary" size="sm" data-testid="add-header" @click="addHeader">
            <Plus class="size-4" aria-hidden="true" />
            {{ t("alerts.channels.form.headerAdd") }}
          </UiButton>
        </fieldset>
        <div v-if="form.method !== 'GET'" class="space-y-1">
          <label for="webhook-body" class="block text-sm font-medium">{{ t("alerts.channels.form.body") }}</label>
          <textarea
            id="webhook-body"
            v-model="form.bodyTemplate"
            rows="5"
            spellcheck="false"
            aria-describedby="webhook-body-hint"
            class="block w-full rounded-lg border border-input bg-card px-3 py-2 font-mono text-xs"
            data-testid="webhook-body"
          />
          <p id="webhook-body-hint" class="text-xs text-muted-foreground">
            {{ t("alerts.channels.form.bodyHint") }} <code class="font-mono">{{ placeholderList }}</code>
          </p>
        </div>
        <p v-else class="text-sm text-muted-foreground">{{ t("alerts.channels.form.bodyNone") }}</p>
        <UiInput
          v-model="form.hmacSecret"
          type="password"
          :label="t('alerts.channels.form.hmac')"
          :hint="editing?.summary.hmac_set ? `${t('alerts.channels.form.secretSet')}. ${t('alerts.channels.form.keepSecret')}` : t('alerts.channels.form.hmacHint')"
          autocomplete="new-password"
          mono
          data-testid="webhook-hmac"
        />
        <label v-if="editing?.summary.hmac_set" class="flex items-center gap-2 text-sm">
          <input v-model="form.hmacRemove" type="checkbox" class="size-4 accent-primary" />
          {{ t("alerts.channels.form.hmacRemove") }}
        </label>
      </template>

      <UiAlert v-if="error" variant="error" data-testid="channel-error">{{ error }}</UiAlert>
      <div class="flex justify-end gap-2">
        <UiButton variant="secondary" @click="open = false">{{ t("common.cancel") }}</UiButton>
        <UiButton type="submit" :loading="saving" data-testid="channel-submit">{{ t("common.save") }}</UiButton>
      </div>
    </form>
  </UiDialog>
</template>
