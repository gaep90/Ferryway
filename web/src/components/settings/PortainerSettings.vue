<script setup lang="ts">
import { Anchor, Cable, ChevronDown, ChevronRight, KeyRound, Pencil, Plus, ShieldCheck, Trash2, TriangleAlert } from "@lucide/vue";
import { computed, nextTick, onMounted, reactive, ref, watch } from "vue";
import { useI18n } from "vue-i18n";
import { ApiError } from "@/api/client";
import { portainerApi } from "@/api/endpoints";
import { schedulesApi } from "@/api/schedules";
import type { PortainerCertificate, PortainerInstance, PortainerInstanceInput } from "@/api/types";
import TypedNameDialog from "@/components/nodes/TypedNameDialog.vue";
import StepUpDialog from "@/components/StepUpDialog.vue";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiBadge from "@/components/ui/UiBadge.vue";
import UiButton from "@/components/ui/UiButton.vue";
import UiDialog from "@/components/ui/UiDialog.vue";
import UiInput from "@/components/ui/UiInput.vue";
import { useLocale } from "@/i18n";
import { type ErrorContext, errorKey } from "@/lib/errors";
import { formatDateTime } from "@/lib/format";
import { looksLikePem, portainerVersionSupported, type TlsMode, urlIsHttp, urlWithoutScheme, validPortainerUrl } from "@/lib/stacks";
import { useAuthStore } from "@/stores/auth";
import PortainerBackups from "./PortainerBackups.vue";
import PortainerEnvironments from "./PortainerEnvironments.vue";
import PortainerRemovedBackups from "./PortainerRemovedBackups.vue";

/**
 * Settings → Portainer. The API key is write-only: it is typed, sent once with a step-up code and
 * dropped from this component as soon as the instance is saved or the form is closed.
 */
const { t } = useI18n();
const { locale } = useLocale();
const auth = useAuthStore();

const instances = ref<PortainerInstance[]>([]);
const loaded = ref(false);
const loadError = ref("");
const success = ref("");

async function load() {
  try {
    instances.value = [...(await portainerApi.list())].sort((a, b) => a.name.localeCompare(b.name));
    loaded.value = true;
    loadError.value = "";
  } catch (err) {
    loadError.value = t(errorKey(err));
  }
}
onMounted(load);

/** The configuration backups run on the installation's clock; without its name the browser's zone
 * is used. */
const zone = ref("");
onMounted(async () => {
  try {
    zone.value = (await schedulesApi.settings()).installation_time_zone;
  } catch {
    /* times in the browser's zone */
  }
});

function tlsMode(i: PortainerInstance): TlsMode | "http" {
  if (urlIsHttp(i.url)) return "http";
  if (i.tls_mode) return i.tls_mode;
  if (i.pinned_cert_sha256) return "pinned";
  if (i.has_ca_pem) return "ca";
  return "system";
}

function shortFingerprint(value: string | null | undefined): string {
  const v = value ?? "";
  return v.length > 23 ? `${v.slice(0, 23)}…` : v;
}

// Test connection
const tests = reactive<Record<string, { busy: boolean; ok?: boolean; text?: string; warn?: string }>>({});

async function test(i: PortainerInstance) {
  tests[i.id] = { busy: true };
  try {
    const r = await portainerApi.test(i.id);
    const version = r.version ?? t("common.unknown");
    const supported = r.supported ?? portainerVersionSupported(r.version);
    tests[i.id] = {
      busy: false,
      ok: true,
      text: t("portainer.test.ok", { version, n: r.environment_count ?? 0 }),
      warn: supported === false ? t("portainer.test.unsupported", { version }) : "",
    };
  } catch (err) {
    tests[i.id] = { busy: false, ok: false, text: t(errorKey(err, "portainer")) };
  }
  void load();
}

// Environments (admin endpoint)
const openEnvironments = reactive<Record<string, boolean>>({});

// Add / edit form
const formOpen = ref(false);
const editing = ref<PortainerInstance | null>(null);
const form = reactive({
  name: "",
  url: "",
  apiKey: "",
  tls: "system" as TlsMode,
  caPem: "",
  allowHttp: false,
  trust: false,
  keepPinned: false,
});
const cert = ref<PortainerCertificate | null>(null);
const certBusy = ref(false);
/** Looking for how the address answers. */
const finding = ref(false);
const certError = ref("");
const errs = reactive({ name: "", url: "", apiKey: "", tls: "", caPem: "" });
/** True while the form is hidden for the step-up dialog: its data is kept until saved. */
const awaitingStepUp = ref(false);
const saved = ref(false);

function resetForm(instance: PortainerInstance | null) {
  editing.value = instance;
  Object.assign(form, {
    name: instance?.name ?? "",
    url: instance?.url ?? "",
    apiKey: "",
    tls: instance ? (tlsMode(instance) === "http" ? "system" : tlsMode(instance)) : "system",
    caPem: "",
    allowHttp: instance?.allow_http ?? false,
    trust: false,
    keepPinned: Boolean(instance?.pinned_cert_sha256),
  });
  cert.value = null;
  certError.value = "";
  Object.assign(errs, { name: "", url: "", apiKey: "", tls: "", caPem: "" });
}

function openForm(instance: PortainerInstance | null = null) {
  success.value = "";
  resetForm(instance);
  formOpen.value = true;
}

watch(formOpen, (open) => {
  // Closed by the user (not for the step-up): drop everything typed, the key included.
  if (!open && !awaitingStepUp.value) resetForm(null);
});

watch(
  () => form.url,
  () => {
    cert.value = null;
    form.trust = false;
  },
);

const isHttp = computed(() => urlIsHttp(form.url));

/** Completes an address typed without https://; false when nothing answers there. */
async function completeAddress(): Promise<boolean> {
  if (!urlWithoutScheme(form.url)) return true;
  const typed = form.url.trim();
  finding.value = true;
  try {
    const found = await portainerApi.address(typed);
    if (form.url.trim() !== typed) return false; // changed meanwhile
    form.url = found.url;
    await nextTick(); // the watcher above drops the certificate of the address before
    if (found.certificate && form.tls === "system") form.tls = "pinned";
    if (found.certificate && form.tls === "pinned") {
      cert.value = found.certificate;
      form.keepPinned = false;
    }
    return true;
  } catch (err) {
    errs.url = "";
    await nextTick(); // the same text twice in a row is shown again
    errs.url = err instanceof ApiError && err.code === "unreachable" ? t("portainer.form.nothingAnswers", { address: typed }) : t(errorKey(err, "portainer"));
    return false;
  } finally {
    finding.value = false;
  }
}

async function fetchCertificate() {
  certError.value = "";
  cert.value = null;
  form.trust = false;
  if (!(await completeAddress()) || cert.value) return;
  if (!validPortainerUrl(form.url) || isHttp.value) {
    errs.url = t("errors.portainerUrl");
    return;
  }
  certBusy.value = true;
  try {
    cert.value = await portainerApi.certificate(form.url.trim());
    form.keepPinned = false;
  } catch (err) {
    certError.value = t(errorKey(err, "portainer"));
  } finally {
    certBusy.value = false;
  }
}

function buildBody(): PortainerInstanceInput | null {
  Object.assign(errs, { name: "", url: "", apiKey: "", tls: "", caPem: "" });
  const editingNow = editing.value;
  const name = form.name.trim();
  const url = form.url.trim();
  if (!name) errs.name = t("errors.required");
  if (!validPortainerUrl(url)) errs.url = t("errors.portainerUrl");
  else if (isHttp.value && !form.allowHttp) errs.url = t("errors.portainerHttp");
  if (!editingNow && !form.apiKey.trim()) errs.apiKey = t("errors.keyRequired");

  const body: PortainerInstanceInput = { name, url, allow_http: isHttp.value && form.allowHttp };
  if (form.apiKey.trim()) body.api_key = form.apiKey.trim();

  if (isHttp.value) {
    body.pinned_cert_pem = null;
    body.ca_pem = null;
  } else if (form.tls === "system") {
    body.pinned_cert_pem = null;
    body.ca_pem = null;
  } else if (form.tls === "pinned") {
    if (cert.value && form.trust) {
      body.pinned_cert_pem = cert.value.pem;
      body.ca_pem = null;
    } else if (!(editingNow?.pinned_cert_sha256 && form.keepPinned && !cert.value)) {
      errs.tls = t("errors.certificateNotTrusted");
    }
  } else if (form.tls === "ca") {
    const pem = form.caPem.trim();
    if (pem) {
      if (looksLikePem(pem)) {
        body.ca_pem = pem;
        body.pinned_cert_pem = null;
      } else errs.caPem = t("errors.pemFormat");
    } else if (!editingNow?.has_ca_pem) errs.caPem = t("errors.pemFormat");
  }
  // The stored key goes only to the server it was confirmed for (central: api_key_required).
  if (
    editingNow &&
    !body.api_key &&
    !errs.url &&
    (url !== editingNow.url ||
      body.allow_http !== (editingNow.allow_http ?? false) ||
      form.tls !== (tlsMode(editingNow) === "http" ? "system" : tlsMode(editingNow)) ||
      Boolean(body.pinned_cert_pem) ||
      Boolean(body.ca_pem))
  )
    errs.apiKey = t("errors.portainerKeyAgain");
  if (Object.values(errs).some(Boolean)) return null;
  return body;
}

// Step-up shared by save and delete
const stepUp = reactive({
  open: false,
  summary: "",
  confirmLabel: "",
  danger: false,
  context: "portainer" as ErrorContext,
  action: async (_code: string): Promise<void> => {},
  after: (): void => {},
});

async function submitForm() {
  if (finding.value || !(await completeAddress())) return;
  const body = buildBody();
  if (!body) return;
  const instance = editing.value;
  saved.value = false;
  awaitingStepUp.value = true;
  formOpen.value = false;
  Object.assign(stepUp, {
    open: true,
    danger: false,
    context: "portainer",
    confirmLabel: t("portainer.form.save"),
    summary: instance
      ? t("portainer.form.summaryEdit", { name: instance.name })
      : t("portainer.form.summaryAdd", { name: body.name ?? "", url: body.url ?? "" }),
    action: async (code: string) => {
      if (instance) await portainerApi.update(instance.id, body, code);
      else await portainerApi.create(body, code);
      saved.value = true;
    },
    after: () => {
      success.value = instance
        ? t("portainer.form.updated", { name: body.name ?? instance.name })
        : t("portainer.form.added", { name: body.name ?? "" });
    },
  });
}

watch(
  () => stepUp.open,
  (open) => {
    if (open || !awaitingStepUp.value) return;
    awaitingStepUp.value = false;
    if (saved.value) {
      // The key was sent: forget it.
      resetForm(null);
      saved.value = false;
    } else {
      // Cancelled or refused: back to the form with what was typed.
      formOpen.value = true;
    }
  },
);

async function onStepUpDone() {
  stepUp.after();
  await load();
}

// Delete
const deleting = ref<PortainerInstance | null>(null);
const deleteOpen = ref(false);

function askDelete(i: PortainerInstance) {
  success.value = "";
  deleting.value = { ...i };
  deleteOpen.value = true;
}

function onDeleteTyped(typed: string) {
  const i = deleting.value;
  if (!i) return;
  Object.assign(stepUp, {
    open: true,
    danger: true,
    context: "deletePortainer",
    confirmLabel: t("portainer.actions.delete"),
    summary: t("portainer.delete.summary", { name: i.name }),
    action: async (code: string) => {
      await portainerApi.remove(i.id, typed, code);
    },
    after: () => {
      success.value = t("portainer.delete.done", { name: i.name });
    },
  });
}
</script>

<template>
  <section
    class="space-y-4 rounded-xl border border-border bg-card p-5"
    aria-labelledby="portainer-title"
    data-testid="portainer-settings"
  >
    <div class="flex flex-wrap items-start justify-between gap-3">
      <div>
        <h2 id="portainer-title" class="flex items-center gap-2 text-lg font-semibold">
          <Anchor class="size-5 text-muted-foreground" aria-hidden="true" />
          {{ t("portainer.title") }}
        </h2>
        <p class="mt-1 text-sm text-muted-foreground">{{ auth.isAdmin ? t("portainer.intro") : t("portainer.readOnly") }}</p>
      </div>
      <UiButton v-if="auth.isAdmin" size="sm" data-testid="portainer-add" @click="openForm()">
        <Plus class="size-4" aria-hidden="true" />
        {{ t("portainer.add") }}
      </UiButton>
    </div>

    <UiAlert v-if="success" variant="success" data-testid="portainer-success">{{ success }}</UiAlert>
    <UiAlert v-if="loadError" variant="error">{{ loadError }}</UiAlert>
    <p v-else-if="!loaded" role="status" class="text-sm text-muted-foreground">{{ t("common.loading") }}</p>
    <p v-else-if="instances.length === 0" class="text-sm text-muted-foreground" data-testid="portainer-empty">
      {{ t("portainer.empty") }}
    </p>

    <ul v-else class="divide-y divide-border">
      <li v-for="i in instances" :key="i.id" class="space-y-3 py-3" :data-testid="`portainer-${i.name}`">
        <div class="flex flex-wrap items-start justify-between gap-3">
          <div class="min-w-0 space-y-1 text-sm">
            <p class="font-medium">{{ i.name }}</p>
            <p class="font-mono text-xs break-all text-muted-foreground">{{ i.url }}</p>
            <p class="flex flex-wrap items-center gap-1.5">
              <UiBadge v-if="tlsMode(i) === 'http'" tone="warning" :icon="TriangleAlert" data-testid="tls-mode">{{ t("portainer.tls.http") }}</UiBadge>
              <UiBadge v-else-if="tlsMode(i) === 'pinned'" :icon="ShieldCheck" data-testid="tls-mode">
                {{ t("portainer.tls.pinned", { fingerprint: shortFingerprint(i.pinned_cert_sha256) }) }}
              </UiBadge>
              <UiBadge v-else-if="tlsMode(i) === 'ca'" :icon="ShieldCheck" data-testid="tls-mode">{{ t("portainer.tls.ca") }}</UiBadge>
              <UiBadge v-else :icon="ShieldCheck" data-testid="tls-mode">{{ t("portainer.tls.system") }}</UiBadge>
              <span v-if="i.version" class="text-xs text-muted-foreground">{{ t("portainer.columns.version") }} {{ i.version }}</span>
              <UiBadge v-if="i.version && i.version_supported === false" tone="warning" :icon="TriangleAlert" data-testid="version-unsupported">
                {{ t("portainer.versionUnchecked") }}
              </UiBadge>
            </p>
            <p class="text-xs text-muted-foreground" data-testid="portainer-status">
              <template v-if="i.last_error">
                <span class="font-mono text-danger">{{ i.last_error }}</span>
              </template>
              <template v-else-if="i.last_ok_at">{{ t("portainer.lastOk", { time: formatDateTime(i.last_ok_at, locale) }) }}</template>
              <template v-else>{{ t("portainer.neverChecked") }}</template>
            </p>
          </div>
          <div v-if="auth.isAdmin" class="flex flex-wrap gap-1.5">
            <UiButton variant="secondary" size="sm" :loading="tests[i.id]?.busy" :data-testid="`portainer-test-${i.name}`" @click="test(i)">
              <Cable class="size-4" aria-hidden="true" />
              {{ t("portainer.actions.test") }}
            </UiButton>
            <UiButton
              variant="secondary"
              size="sm"
              :aria-expanded="Boolean(openEnvironments[i.id])"
              :data-testid="`portainer-envs-${i.name}`"
              @click="openEnvironments[i.id] = !openEnvironments[i.id]"
            >
              <component :is="openEnvironments[i.id] ? ChevronDown : ChevronRight" class="size-4" aria-hidden="true" />
              {{ openEnvironments[i.id] ? t("portainer.actions.hideEnvironments") : t("portainer.actions.environments") }}
            </UiButton>
            <UiButton variant="secondary" size="sm" :data-testid="`portainer-edit-${i.name}`" @click="openForm(i)">
              <Pencil class="size-4" aria-hidden="true" />
              {{ t("portainer.actions.edit") }}
            </UiButton>
            <UiButton variant="secondary" size="sm" :data-testid="`portainer-delete-${i.name}`" @click="askDelete(i)">
              <Trash2 class="size-4" aria-hidden="true" />
              {{ t("portainer.actions.delete") }}
            </UiButton>
          </div>
        </div>
        <div v-if="tests[i.id] && !tests[i.id]!.busy" class="space-y-2" :data-testid="`portainer-test-result-${i.name}`">
          <UiAlert :variant="tests[i.id]!.ok ? 'success' : 'error'">{{ tests[i.id]!.text }}</UiAlert>
          <UiAlert v-if="tests[i.id]!.warn" variant="warning">{{ tests[i.id]!.warn }}</UiAlert>
        </div>
        <PortainerEnvironments v-if="auth.isAdmin && openEnvironments[i.id]" :instance="i" />
        <PortainerBackups :instance="i" :admin="auth.isAdmin" :zone="zone" />
      </li>
    </ul>

    <PortainerRemovedBackups v-if="loaded" :admin="auth.isAdmin" :instances="instances.length" />

    <UiDialog
      v-model:open="formOpen"
      wide
      :title="editing ? t('portainer.form.editTitle', { name: editing.name }) : t('portainer.form.addTitle')"
      :description="t('portainer.form.intro')"
    >
      <form class="space-y-4" novalidate data-testid="portainer-form" @submit.prevent="submitForm">
        <UiInput
          v-model="form.name"
          :label="t('portainer.form.name')"
          :hint="t('portainer.form.nameHint')"
          :error="errs.name"
          autocomplete="off"
          spellcheck="false"
          maxlength="64"
          data-testid="portainer-name"
        />
        <UiInput
          v-model="form.url"
          :label="t('portainer.form.url')"
          :hint="t('portainer.form.urlHint')"
          :error="errs.url"
          inputmode="url"
          autocomplete="off"
          spellcheck="false"
          data-testid="portainer-url"
        />
        <UiInput
          v-model="form.apiKey"
          type="password"
          :label="t('portainer.form.key')"
          :hint="editing ? `${t('portainer.form.keyEditHint')} ${t('portainer.form.keyHint')}` : t('portainer.form.keyHint')"
          :error="errs.apiKey"
          autocomplete="new-password"
          spellcheck="false"
          data-testid="portainer-key"
        />

        <div v-if="isHttp" class="space-y-2" data-testid="portainer-http">
          <label class="flex items-start gap-2 text-sm">
            <input v-model="form.allowHttp" type="checkbox" class="mt-0.5 size-4 accent-primary" data-testid="portainer-allow-http" />
            <span class="font-medium">{{ t("portainer.form.allowHttp") }}</span>
          </label>
          <UiAlert variant="warning">{{ t("portainer.form.allowHttpWarning") }}</UiAlert>
        </div>

        <fieldset v-else class="space-y-3">
          <legend class="text-sm font-medium">{{ t("portainer.form.tls") }}</legend>
          <label class="flex items-start gap-2 text-sm">
            <input v-model="form.tls" type="radio" name="tls" value="system" class="mt-0.5 size-4 accent-primary" data-testid="tls-system" />
            <span>
              <span class="font-medium">{{ t("portainer.form.tlsSystem") }}</span>
              <span class="block text-muted-foreground">{{ t("portainer.form.tlsSystemHint") }}</span>
            </span>
          </label>
          <label class="flex items-start gap-2 text-sm">
            <input v-model="form.tls" type="radio" name="tls" value="pinned" class="mt-0.5 size-4 accent-primary" data-testid="tls-pinned" />
            <span>
              <span class="font-medium">{{ t("portainer.form.tlsPinned") }}</span>
              <span class="block text-muted-foreground">{{ t("portainer.form.tlsPinnedHint") }}</span>
            </span>
          </label>
          <div v-if="form.tls === 'pinned'" class="space-y-3 pl-6">
            <label v-if="editing?.pinned_cert_sha256 && !cert" class="flex items-start gap-2 text-sm">
              <input v-model="form.keepPinned" type="checkbox" class="mt-0.5 size-4 accent-primary" data-testid="keep-pinned" />
              <span class="break-all">{{ t("portainer.form.keepPinned", { fingerprint: editing.pinned_cert_sha256 }) }}</span>
            </label>
            <UiButton variant="secondary" size="sm" :loading="certBusy" data-testid="cert-fetch" @click="fetchCertificate">
              <KeyRound class="size-4" aria-hidden="true" />
              {{ t("portainer.form.fetch") }}
            </UiButton>
            <UiAlert v-if="certError" variant="error">{{ certError }}</UiAlert>
            <div v-if="cert" class="space-y-2 rounded-lg border border-border p-3 text-sm" data-testid="cert-details">
              <p class="font-medium">{{ t("portainer.form.fetched", { url: form.url.trim() }) }}</p>
              <dl class="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1">
                <dt class="text-muted-foreground">{{ t("portainer.form.fingerprint") }}</dt>
                <dd class="font-mono text-xs break-all" data-testid="cert-fingerprint">{{ cert.sha256 }}</dd>
                <template v-if="cert.subject">
                  <dt class="text-muted-foreground">{{ t("portainer.form.subject") }}</dt>
                  <dd class="break-all">{{ cert.subject }}</dd>
                </template>
                <template v-if="cert.san?.length">
                  <dt class="text-muted-foreground">{{ t("portainer.form.san") }}</dt>
                  <dd class="break-all">{{ cert.san.join(", ") }}</dd>
                </template>
                <template v-if="cert.not_after">
                  <dt class="text-muted-foreground">{{ t("portainer.form.expires") }}</dt>
                  <dd>{{ formatDateTime(cert.not_after, locale) }}</dd>
                </template>
              </dl>
              <label class="flex items-start gap-2">
                <input v-model="form.trust" type="checkbox" class="mt-0.5 size-4 accent-primary" data-testid="cert-trust" />
                <span>{{ t("portainer.form.trust") }}</span>
              </label>
            </div>
            <p v-if="errs.tls" role="alert" class="text-sm text-danger">{{ errs.tls }}</p>
          </div>
          <label class="flex items-start gap-2 text-sm">
            <input v-model="form.tls" type="radio" name="tls" value="ca" class="mt-0.5 size-4 accent-primary" data-testid="tls-ca" />
            <span>
              <span class="font-medium">{{ t("portainer.form.tlsCa") }}</span>
              <span class="block text-muted-foreground">{{ t("portainer.form.tlsCaHint") }}</span>
            </span>
          </label>
          <div v-if="form.tls === 'ca'" class="space-y-1 pl-6">
            <label for="portainer-ca" class="block text-sm font-medium">{{ t("portainer.form.ca") }}</label>
            <textarea
              id="portainer-ca"
              v-model="form.caPem"
              rows="5"
              spellcheck="false"
              :aria-invalid="errs.caPem ? true : undefined"
              class="block w-full rounded-lg border border-input bg-card px-3 py-2 font-mono text-xs"
              data-testid="portainer-ca"
            />
            <p v-if="editing?.has_ca_pem" class="text-xs text-muted-foreground">{{ t("portainer.form.caKeep") }}</p>
            <p v-if="errs.caPem" role="alert" class="text-sm text-danger">{{ errs.caPem }}</p>
          </div>
        </fieldset>

        <div class="flex justify-end gap-2">
          <UiButton variant="secondary" @click="formOpen = false">{{ t("common.cancel") }}</UiButton>
          <UiButton type="submit" :loading="finding" data-testid="portainer-submit">{{ t("common.continue") }}</UiButton>
        </div>
      </form>
    </UiDialog>

    <TypedNameDialog
      v-model:open="deleteOpen"
      :name="deleting?.name ?? ''"
      :title="t('portainer.delete.title', { name: deleting?.name ?? '' })"
      :description="t('portainer.delete.intro')"
      :typed-label="t('portainer.delete.label', { name: deleting?.name ?? '' })"
      :mismatch-text="t('portainer.delete.mismatch', { name: deleting?.name ?? '' })"
      :confirm-label="t('common.continue')"
      @confirm="onDeleteTyped"
    />

    <StepUpDialog
      v-model:open="stepUp.open"
      :mode="stepUp.danger ? 'code' : 'run'"
      :summary="stepUp.summary"
      :action="stepUp.action"
      :confirm-label="stepUp.confirmLabel"
      :danger="stepUp.danger"
      :error-context="stepUp.context"
      @done="onStepUpDone"
    />
  </section>
</template>
