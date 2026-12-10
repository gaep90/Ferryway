<script setup lang="ts">
import { Globe, MessageCircle, Pencil, Plus, Send, Trash2, Webhook } from "@lucide/vue";
import { computed, onMounted, ref } from "vue";
import { useI18n } from "vue-i18n";
import { type AlertChannel, type AlertEventId, type AlertSettings, alertsApi, channelsApi } from "@/api/alerts";
import { ApiError } from "@/api/client";
import TypedNameDialog from "@/components/nodes/TypedNameDialog.vue";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiBadge from "@/components/ui/UiBadge.vue";
import UiButton from "@/components/ui/UiButton.vue";
import UiInput from "@/components/ui/UiInput.vue";
import UiSwitch from "@/components/ui/UiSwitch.vue";
import { languageName, useLocale } from "@/i18n";
import { apiErrorKey, deliveryErrorKey } from "@/lib/alerts";
import { errorKey } from "@/lib/errors";
import { formatDateTime } from "@/lib/format";
import ChannelDialog from "./ChannelDialog.vue";

/** Channel settings (administrators only) and the alert settings card. */
const { t } = useI18n();
const { locale } = useLocale();

const channels = ref<AlertChannel[]>([]);
const events = ref<AlertEventId[]>([]);
const loaded = ref(false);
const error = ref("");
const notice = ref("");
const busy = ref<string | null>(null);
const testResult = ref<{ id: string; ok: boolean; text: string } | null>(null);

const dialogOpen = ref(false);
const editing = ref<AlertChannel | null>(null);
const deleting = ref<AlertChannel | null>(null);
const deleteOpen = ref(false);

const settings = ref<AlertSettings | null>(null);
const webUrl = ref("");
const retention = ref("");
const settingsError = ref("");
const settingsSaved = ref(false);

function message(err: unknown): string {
  const code = err instanceof ApiError ? err.code : null;
  return t(apiErrorKey(code) ?? errorKey(err));
}

function deliveryError(code: string | null): string {
  const { key, status } = deliveryErrorKey(code);
  return t(key, { status: status ?? "" });
}

async function load() {
  try {
    const [list, evs, current] = await Promise.all([channelsApi.list(), alertsApi.events(), alertsApi.settings()]);
    channels.value = list;
    events.value = evs.map((e) => e.id);
    settings.value = current;
    webUrl.value = current.web_url ?? "";
    retention.value = String(current.retention_days);
    error.value = "";
  } catch (err) {
    error.value = message(err);
  } finally {
    loaded.value = true;
  }
}
onMounted(load);

function openNew() {
  editing.value = null;
  notice.value = "";
  dialogOpen.value = true;
}

function openEdit(channel: AlertChannel) {
  editing.value = channel;
  notice.value = "";
  dialogOpen.value = true;
}

async function onSaved() {
  notice.value = t("alerts.channels.saved");
  await load();
}

async function toggle(channel: AlertChannel, enabled: boolean) {
  busy.value = channel.id;
  try {
    const updated = await channelsApi.update(channel.id, { enabled });
    channels.value = channels.value.map((c) => (c.id === updated.id ? updated : c));
  } catch (err) {
    error.value = message(err);
  } finally {
    busy.value = null;
  }
}

async function sendTest(channel: AlertChannel) {
  busy.value = channel.id;
  testResult.value = null;
  try {
    const result = await channelsApi.test(channel.id);
    testResult.value = {
      id: channel.id,
      ok: result.ok,
      text: result.ok ? t("alerts.channels.testSent") : t("alerts.channels.testFailed", { error: deliveryError(result.error) }),
    };
  } catch (err) {
    testResult.value = { id: channel.id, ok: false, text: message(err) };
  } finally {
    busy.value = null;
  }
}

function askDelete(channel: AlertChannel) {
  deleting.value = channel;
  deleteOpen.value = true;
}

async function confirmDelete() {
  const channel = deleting.value;
  if (!channel) return;
  try {
    await channelsApi.remove(channel.id);
    notice.value = t("alerts.channels.deleted");
    await load();
  } catch (err) {
    error.value = message(err);
  }
}

async function saveSettings() {
  settingsError.value = "";
  settingsSaved.value = false;
  try {
    const days = Number.parseInt(retention.value, 10);
    const saved = await alertsApi.saveSettings({
      web_url: webUrl.value.trim() || null,
      ...(Number.isFinite(days) ? { retention_days: days } : {}),
    });
    settings.value = saved;
    webUrl.value = saved.web_url ?? "";
    retention.value = String(saved.retention_days);
    settingsSaved.value = true;
  } catch (err) {
    settingsError.value = message(err);
  }
}

const kindIcon = { telegram: MessageCircle, webhook: Webhook };
const when = (iso: string | null) => formatDateTime(iso, locale.value);
const sorted = computed(() => [...channels.value].sort((a, b) => a.name.localeCompare(b.name)));
</script>

<template>
  <div class="space-y-5">
    <p class="text-sm text-zinc-600 dark:text-zinc-400">{{ t("alerts.channels.intro") }}</p>
    <UiAlert v-if="error" variant="error">{{ error }}</UiAlert>
    <UiAlert v-if="notice" variant="success">{{ notice }}</UiAlert>

    <div class="flex justify-end">
      <UiButton data-testid="add-channel" @click="openNew">
        <Plus class="size-4" aria-hidden="true" />
        {{ t("alerts.channels.add") }}
      </UiButton>
    </div>

    <ul class="space-y-3">
      <li class="flex items-center gap-3 rounded-xl border border-zinc-200 bg-white p-4 dark:border-zinc-800 dark:bg-zinc-900">
        <Globe class="size-5 text-zinc-500" aria-hidden="true" />
        <div>
          <p class="font-medium">{{ t("alerts.channels.webApp") }}</p>
          <p class="text-sm text-zinc-600 dark:text-zinc-400">{{ t("alerts.channels.webAppNote") }}</p>
        </div>
      </li>
      <li
        v-for="ch in sorted"
        :key="ch.id"
        class="space-y-3 rounded-xl border border-zinc-200 bg-white p-4 dark:border-zinc-800 dark:bg-zinc-900"
        :data-testid="`channel-${ch.name}`"
      >
        <div class="flex flex-wrap items-start justify-between gap-3">
          <div class="flex items-start gap-3">
            <component :is="kindIcon[ch.kind]" class="mt-0.5 size-5 text-zinc-500" aria-hidden="true" />
            <div class="space-y-1">
              <p class="font-medium">{{ ch.name }}</p>
              <p class="text-sm text-zinc-600 dark:text-zinc-400">
                {{ t(`alerts.channels.kinds.${ch.kind}`) }} · {{ languageName(ch.language) }} ·
                {{ ch.events === null ? t("alerts.channels.allEvents") : t("alerts.channels.someEvents", { count: ch.events.length }) }} ·
                {{ t("alerts.channels.minSeverityShort", { severity: t(`alerts.severities.${ch.min_severity}`) }) }}
              </p>
              <p v-if="ch.kind === 'telegram'" class="font-mono text-xs text-zinc-600 dark:text-zinc-400">{{ ch.summary.chat_id }}</p>
              <p v-else class="font-mono text-xs text-zinc-600 dark:text-zinc-400">{{ ch.summary.method }} {{ ch.summary.url_hint }}</p>
              <p v-if="ch.last_sent_at" class="text-xs text-zinc-600 dark:text-zinc-400">
                {{ t("alerts.channels.lastSent", { time: when(ch.last_sent_at) }) }}
              </p>
              <p v-if="ch.last_error" class="text-xs text-red-800 dark:text-red-300" data-testid="channel-last-error">
                {{ t("alerts.channels.lastError", { time: when(ch.last_error_at), error: deliveryError(ch.last_error) }) }}
              </p>
              <UiBadge v-if="ch.failed_deliveries > 0" tone="danger">
                {{ t("alerts.list.deliveryFailed", { channel: ch.name }) }} ({{ ch.failed_deliveries }})
              </UiBadge>
            </div>
          </div>
          <UiSwitch
            :checked="ch.enabled"
            :label="ch.name"
            :on-text="t('alerts.channels.enabled')"
            :off-text="t('alerts.channels.disabled')"
            :busy="busy === ch.id"
            @change="toggle(ch, $event)"
          />
        </div>
        <div class="flex flex-wrap gap-2">
          <UiButton size="sm" variant="secondary" :loading="busy === ch.id" :data-testid="`test-${ch.name}`" @click="sendTest(ch)">
            <Send class="size-4" aria-hidden="true" />
            {{ t("alerts.channels.test") }}
          </UiButton>
          <UiButton size="sm" variant="secondary" :data-testid="`edit-${ch.name}`" @click="openEdit(ch)">
            <Pencil class="size-4" aria-hidden="true" />
            {{ t("alerts.channels.edit") }}
          </UiButton>
          <UiButton size="sm" variant="ghost" :data-testid="`delete-${ch.name}`" @click="askDelete(ch)">
            <Trash2 class="size-4" aria-hidden="true" />
            {{ t("alerts.channels.delete") }}
          </UiButton>
        </div>
        <UiAlert v-if="testResult?.id === ch.id" :variant="testResult.ok ? 'success' : 'error'" data-testid="test-result">
          {{ testResult.text }}
        </UiAlert>
      </li>
    </ul>
    <p v-if="loaded && !channels.length && !error" class="text-sm text-zinc-600 dark:text-zinc-400">{{ t("alerts.channels.empty") }}</p>

    <form
      v-if="settings"
      class="space-y-4 rounded-xl border border-zinc-200 bg-white p-4 dark:border-zinc-800 dark:bg-zinc-900"
      novalidate
      data-testid="alert-settings"
      @submit.prevent="saveSettings"
    >
      <h2 class="font-semibold">{{ t("alerts.settings.title") }}</h2>
      <UiInput
        v-model="webUrl"
        :label="t('alerts.settings.webUrl')"
        :hint="t('alerts.settings.webUrlHint')"
        placeholder="https://ferryway.example.test"
        autocomplete="off"
        data-testid="web-url"
      />
      <UiInput v-model="retention" type="number" min="7" max="3650" :label="t('alerts.settings.retention')" class="max-w-xs" />
      <UiAlert v-if="settingsError" variant="error">{{ settingsError }}</UiAlert>
      <UiAlert v-if="settingsSaved" variant="success">{{ t("alerts.settings.saved") }}</UiAlert>
      <div class="flex justify-end">
        <UiButton type="submit" data-testid="save-settings">{{ t("common.save") }}</UiButton>
      </div>
    </form>

    <ChannelDialog v-model:open="dialogOpen" :channel="editing" :events="events" @saved="onSaved" />
    <TypedNameDialog
      v-if="deleting"
      v-model:open="deleteOpen"
      :title="t('alerts.channels.deleteTitle', { name: deleting.name })"
      :description="t('alerts.channels.deleteText')"
      :name="deleting.name"
      :confirm-label="t('alerts.channels.delete')"
      :typed-label="t('alerts.channels.deleteConfirm')"
      :mismatch-text="t('alerts.channels.deleteMismatch', { name: deleting.name })"
      @confirm="confirmDelete"
    />
  </div>
</template>
