<script setup lang="ts">
import { Cable, KeyRound } from "@lucide/vue";
import { computed, reactive, ref, watch } from "vue";
import { useI18n } from "vue-i18n";
import { StepUpError } from "@/api/client";
import { type Destination, destinationsApi, type TestResult } from "@/api/destinations";
import StepUpDialog from "@/components/StepUpDialog.vue";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiButton from "@/components/ui/UiButton.vue";
import UiDialog from "@/components/ui/UiDialog.vue";
import UiInput from "@/components/ui/UiInput.vue";
import UiSelect from "@/components/ui/UiSelect.vue";
import {
  destinationErrorKey,
  emptyForm,
  forgetSecrets,
  formBody,
  formOf,
  type FormState,
  KINDS,
  missingFields,
  S3_PROVIDERS,
} from "@/lib/destinations";
import TestSteps from "./TestSteps.vue";

/**
 * Add or edit a destination. Secrets are write-only: typed here, sent once (test and save) and
 * dropped as soon as the destination is saved or the form is closed. Adding needs a passing test
 * of exactly the current form (and, for SFTP, the confirmed host key); saving asks for a step-up
 * code, and the central runs the test again before it stores anything.
 */
const open = defineModel<boolean>("open", { required: true });
const props = defineProps<{ destination: Destination | null }>();
const emit = defineEmits<{ saved: [message: string] }>();
const { t } = useI18n();

const form = reactive<FormState>(emptyForm());
const errs = reactive<Record<string, string>>({});
const testResult = ref<TestResult | null>(null);
const testedBody = ref("");
const testing = ref(false);
const formError = ref("");
const trustKey = ref(false);
const awaitingStepUp = ref(false);
/** The form comes back after the code dialog: what was typed stays, with the reason. */
let returning = false;
/** "Forget this key": the server was installed again and shows a new key to confirm. */
const newKey = ref(false);
const saved = ref(false);
const stepUpOpen = ref(false);

const editing = computed(() => props.destination);
/** The settings must pass the test first: a new destination, or a server with a new key. */
const mustTest = computed(() => !editing.value || newKey.value);
// Stored secrets go only to the server they were entered for: with a new key, enter them again.
const stored = computed(() => (newKey.value ? {} : editing.value?.secrets_set ?? {}));

function reset() {
  Object.assign(form, editing.value ? formOf(editing.value) : emptyForm());
  for (const k of Object.keys(errs)) delete errs[k];
  testResult.value = null;
  testedBody.value = "";
  formError.value = "";
  trustKey.value = false;
  newKey.value = false;
}

function forgetKey() {
  newKey.value = true;
  form.hostKeys = "";
  void runTest();
}

watch(open, (isOpen) => {
  if (isOpen && !awaitingStepUp.value && !returning) reset();
  if (isOpen) returning = false;
  // Closed by the user (not for the step-up): drop everything typed, secrets included.
  if (!isOpen && !awaitingStepUp.value) forgetSecrets(form);
});

watch(
  () => form.kind,
  () => {
    testResult.value = null;
    trustKey.value = false;
  },
);

const kindOptions = computed(() => KINDS.map((k) => ({ value: k, label: t(`destinations.kinds.${k}`) })));
const providerOptions = S3_PROVIDERS.map((p) => ({ value: p, label: p }));
const defaultPort = computed(() => {
  if (form.kind === "smb") return "445";
  if (form.kind === "sftp") return "22";
  if (form.kind === "ftp") return form.tls === "implicit" ? "990" : "21";
  return "";
});
const remoteKind = computed(() => ["smb", "sftp", "ftp"].includes(form.kind));
const bodyKey = computed(() => JSON.stringify(formBody(form)));
const testedOk = computed(() => testResult.value?.ok === true && testedBody.value === bodyKey.value);
const presentedKey = computed(() => (form.kind === "sftp" && mustTest.value ? testResult.value?.host_key ?? null : null));
const pinnedFingerprint = computed(() => {
  const d = editing.value;
  if (!d || d.kind !== "sftp") return "";
  return d.host_key_fingerprint ?? "";
});

function validate(): boolean {
  for (const k of Object.keys(errs)) delete errs[k];
  if (!form.name.trim()) errs.name = t("destinations.errors.required");
  for (const f of missingFields(form, stored.value)) errs[f] = t("destinations.errors.required");
  return Object.keys(errs).length === 0;
}

async function runTest() {
  formError.value = "";
  for (const k of Object.keys(errs)) delete errs[k];
  for (const f of missingFields(form, stored.value)) errs[f] = t("destinations.errors.required");
  if (Object.keys(errs).length) return;
  testing.value = true;
  testResult.value = null;
  trustKey.value = false;
  const body = formBody(form);
  // A key presented by the server is never sent back unconfirmed.
  if (form.kind === "sftp" && mustTest.value) delete body.params.host_keys;
  try {
    testResult.value = await destinationsApi.testForm(body);
    testedBody.value = JSON.stringify(formBody(form));
  } catch (err) {
    formError.value = t(destinationErrorKey(err));
  } finally {
    testing.value = false;
  }
}

watch(trustKey, (trusted) => {
  if (!presentedKey.value) return;
  form.hostKeys = trusted ? presentedKey.value : "";
  if (trusted) testedBody.value = JSON.stringify(formBody(form));
});

const canSave = computed(() => {
  if (!mustTest.value) return true;
  if (!testedOk.value) return false;
  if (form.kind === "sftp" && !form.hostKeys) return false;
  return true;
});

function submit() {
  formError.value = "";
  if (!validate()) return;
  if (!canSave.value) {
    formError.value = t("destinations.form.testFirst");
    return;
  }
  saved.value = false;
  awaitingStepUp.value = true;
  open.value = false;
  stepUpOpen.value = true;
}

const summary = computed(() =>
  editing.value
    ? t("destinations.form.summaryEdit", { name: editing.value.name })
    : t("destinations.form.summaryAdd", { name: form.name.trim() }),
);

async function save(code: string) {
  const body = formBody(form);
  const d = editing.value;
  try {
    if (d) {
      const patch: Record<string, unknown> = { params: body.params, root: body.root };
      if (form.name.trim() !== d.name) patch.name = form.name.trim();
      if (Object.keys(body.secrets).length) patch.secrets = body.secrets;
      await destinationsApi.update(d.id, patch, code);
    } else {
      await destinationsApi.create({ ...body, name: form.name.trim() }, code);
    }
    saved.value = true;
  } catch (err) {
    // A refused code stays in the step-up dialog; anything else goes back to the form.
    if (err instanceof StepUpError) throw err;
    formError.value = t(destinationErrorKey(err));
  }
}

watch(stepUpOpen, (isOpen) => {
  if (isOpen || !awaitingStepUp.value) return;
  awaitingStepUp.value = false;
  if (saved.value) {
    const name = form.name.trim();
    forgetSecrets(form);
    saved.value = false;
    emit("saved", editing.value ? t("destinations.form.updated", { name }) : t("destinations.form.added", { name }));
  } else {
    returning = true;
    open.value = true;
  }
});
</script>

<template>
  <UiDialog
    v-model:open="open"
    wide
    :title="editing ? t('destinations.form.editTitle', { name: editing.name }) : t('destinations.form.addTitle')"
    :description="t('destinations.form.intro')"
  >
    <form class="space-y-4" novalidate data-testid="destination-form" @submit.prevent="submit">
      <UiInput
        v-model="form.name"
        :label="t('destinations.form.name')"
        :hint="t('destinations.form.nameHint')"
        :error="errs.name"
        maxlength="64"
        autocomplete="off"
        spellcheck="false"
        data-testid="dest-name"
      />
      <UiSelect v-if="!editing" v-model="form.kind" :label="t('destinations.form.kind')" :options="kindOptions" data-testid="dest-kind" />
      <p v-else class="text-sm"><span class="font-medium">{{ t("destinations.form.kind") }}:</span> {{ t(`destinations.kinds.${form.kind}`) }}</p>

      <UiInput
        v-if="form.kind === 'local'"
        v-model="form.path"
        :label="t('destinations.form.path')"
        :hint="t('destinations.form.pathHint')"
        :error="errs.path"
        mono
        spellcheck="false"
        data-testid="dest-path"
      />

      <template v-if="form.kind === 'nfs'">
        <UiInput v-model="form.host" :label="t('destinations.form.host')" :error="errs.host" spellcheck="false" data-testid="dest-host" />
        <UiInput
          v-model="form.exportPath"
          :label="t('destinations.form.export')"
          :hint="t('destinations.form.exportHint')"
          :error="errs.exportPath"
          mono
          spellcheck="false"
          data-testid="dest-export"
        />
        <details class="text-sm" :open="Boolean(form.uid || form.gid)">
          <summary class="cursor-pointer font-medium">{{ t("destinations.form.nfsAdvanced") }}</summary>
          <div class="mt-2 grid gap-3 sm:grid-cols-2">
            <UiInput v-model="form.uid" :label="t('destinations.form.uid')" inputmode="numeric" data-testid="dest-uid" />
            <UiInput v-model="form.gid" :label="t('destinations.form.gid')" inputmode="numeric" data-testid="dest-gid" />
          </div>
          <p class="mt-1 text-muted-foreground">{{ t("destinations.form.uidHint") }}</p>
        </details>
      </template>

      <template v-if="remoteKind">
        <div class="grid gap-3 sm:grid-cols-[1fr_8rem]">
          <UiInput v-model="form.host" :label="t('destinations.form.host')" :error="errs.host" spellcheck="false" data-testid="dest-host" />
          <UiInput
            v-model="form.port"
            :label="t('destinations.form.port')"
            :hint="t('destinations.form.portHint', { port: defaultPort })"
            inputmode="numeric"
            data-testid="dest-port"
          />
        </div>
        <UiInput v-model="form.user" :label="t('destinations.form.user')" :error="errs.user" autocomplete="off" spellcheck="false" data-testid="dest-user" />
      </template>

      <template v-if="form.kind === 'smb'">
        <UiInput v-model="form.share" :label="t('destinations.form.share')" :error="errs.share" spellcheck="false" data-testid="dest-share" />
        <UiInput v-model="form.domain" :label="t('destinations.form.domain')" spellcheck="false" />
      </template>

      <fieldset v-if="form.kind === 'sftp'" class="space-y-2">
        <legend class="text-sm font-medium">{{ t("destinations.form.auth") }}</legend>
        <label class="mr-4 inline-flex items-center gap-2 text-sm">
          <input v-model="form.sftpAuth" type="radio" value="password" class="size-4 accent-primary" />
          {{ t("destinations.form.authPassword") }}
        </label>
        <label class="inline-flex items-center gap-2 text-sm">
          <input v-model="form.sftpAuth" type="radio" value="key" class="size-4 accent-primary" data-testid="dest-auth-key" />
          {{ t("destinations.form.authKey") }}
        </label>
      </fieldset>

      <fieldset v-if="form.kind === 'ftp'" class="space-y-2" data-testid="dest-tls">
        <legend class="text-sm font-medium">{{ t("destinations.form.tls") }}</legend>
        <label v-for="mode in ['explicit', 'implicit', 'none'] as const" :key="mode" class="flex items-center gap-2 text-sm">
          <input v-model="form.tls" type="radio" :value="mode" class="size-4 accent-primary" :data-testid="`dest-tls-${mode}`" />
          {{ t(`destinations.form.tls${mode[0]!.toUpperCase()}${mode.slice(1)}`) }}
        </label>
        <UiAlert v-if="form.tls === 'none'" variant="warning" data-testid="plain-ftp-warning">{{ t("destinations.form.plainFtpWarning") }}</UiAlert>
        <details v-else class="rounded-lg border border-border p-3 text-sm">
          <summary class="cursor-pointer font-medium">{{ t("destinations.form.advanced") }}</summary>
          <label class="mt-2 flex items-start gap-2">
            <input v-model="form.tls12Only" type="checkbox" class="mt-0.5 size-4 accent-primary" data-testid="dest-tls12" />
            <span>
              <span class="font-medium">{{ t("destinations.form.tls12Only") }}</span>
              <span class="block text-muted-foreground">{{ t("destinations.form.tls12OnlyHint") }}</span>
            </span>
          </label>
        </details>
      </fieldset>

      <template v-if="form.kind === 's3'">
        <UiSelect v-model="form.provider" :label="t('destinations.form.provider')" :options="providerOptions" />
        <UiInput
          v-model="form.endpoint"
          :label="t('destinations.form.endpoint')"
          :hint="t('destinations.form.endpointHint')"
          type="url"
          spellcheck="false"
          data-testid="dest-endpoint"
        />
        <UiAlert v-if="(form.endpoint ?? '').trim().toLowerCase().startsWith('http://')" variant="warning" data-testid="plain-s3-warning">{{ t("destinations.form.plainS3Warning") }}</UiAlert>
        <div class="grid gap-3 sm:grid-cols-2">
          <UiInput v-model="form.bucket" :label="t('destinations.form.bucket')" :error="errs.bucket" spellcheck="false" data-testid="dest-bucket" />
          <UiInput v-model="form.region" :label="t('destinations.form.region')" spellcheck="false" />
        </div>
        <label class="flex items-center gap-2 text-sm">
          <input v-model="form.forcePathStyle" type="checkbox" class="size-4 accent-primary" />
          {{ t("destinations.form.forcePathStyle") }}
        </label>
      </template>

      <div v-if="(form.kind === 'ftp' && form.tls !== 'none') || form.kind === 's3'" class="space-y-1">
        <label for="dest-ca" class="block text-sm font-medium">{{ t("destinations.form.ca") }}</label>
        <textarea
          id="dest-ca"
          v-model="form.caPem"
          rows="3"
          spellcheck="false"
          class="block w-full rounded-lg border border-input bg-card px-3 py-2 font-mono text-xs"
        />
        <p class="text-xs text-muted-foreground">{{ t("destinations.form.caHint") }}</p>
      </div>

      <!-- Write-only secrets -->
      <UiInput
        v-if="form.kind === 'smb' || form.kind === 'ftp' || (form.kind === 'sftp' && form.sftpAuth === 'password')"
        v-model="form.password"
        type="password"
        :label="t('destinations.form.password')"
        :hint="stored.password ? t('destinations.form.keepStored') : ''"
        :error="errs.password"
        autocomplete="new-password"
        data-testid="dest-password"
      />
      <div v-if="form.kind === 'sftp' && form.sftpAuth === 'key'" class="space-y-1">
        <label for="dest-key" class="block text-sm font-medium">{{ t("destinations.form.privateKey") }}</label>
        <textarea
          id="dest-key"
          v-model="form.privateKey"
          rows="4"
          spellcheck="false"
          autocomplete="off"
          :aria-invalid="errs.privateKey ? true : undefined"
          class="block w-full rounded-lg border border-input bg-card px-3 py-2 font-mono text-xs"
          data-testid="dest-private-key"
        />
        <p v-if="stored.private_key" class="text-xs text-muted-foreground">{{ t("destinations.form.keepStored") }}</p>
        <p v-if="errs.privateKey" role="alert" class="text-sm text-danger">{{ errs.privateKey }}</p>
      </div>
      <template v-if="form.kind === 's3'">
        <UiInput
          v-model="form.accessKeyId"
          type="password"
          :label="t('destinations.form.accessKeyId')"
          :hint="stored.access_key_id ? t('destinations.form.keepStored') : ''"
          :error="errs.accessKeyId"
          autocomplete="off"
          data-testid="dest-access-key"
        />
        <UiInput
          v-model="form.secretAccessKey"
          type="password"
          :label="t('destinations.form.secretAccessKey')"
          :hint="stored.secret_access_key ? t('destinations.form.keepStored') : ''"
          :error="errs.secretAccessKey"
          autocomplete="new-password"
          data-testid="dest-secret-key"
        />
      </template>

      <UiInput
        v-model="form.root"
        :label="t('destinations.form.root')"
        :hint="t('destinations.form.rootHint')"
        mono
        spellcheck="false"
        data-testid="dest-root"
      />

      <div v-if="editing && pinnedFingerprint && !newKey" class="flex flex-wrap items-center gap-2 text-sm" data-testid="dest-pinned">
        <KeyRound class="size-4 text-muted-foreground" aria-hidden="true" />
        <span class="font-mono text-xs break-all">{{ t("destinations.form.hostKey.pinned", { fingerprint: pinnedFingerprint }) }}</span>
        <UiButton variant="secondary" size="sm" data-testid="dest-host-key-reset" @click="forgetKey">{{ t("destinations.form.hostKey.reset") }}</UiButton>
      </div>

      <div v-if="mustTest" class="space-y-3">
        <UiButton variant="secondary" :loading="testing" data-testid="dest-test" @click="runTest">
          <Cable class="size-4" aria-hidden="true" />
          {{ t("destinations.form.test") }}
        </UiButton>
        <p v-if="testing" role="status" class="text-sm text-muted-foreground">{{ t("destinations.test.running") }}</p>
        <TestSteps v-if="testResult" :result="testResult" />
        <p v-if="form.kind === 'nfs' && testResult && !testResult.ok" class="text-sm" data-testid="dest-nfs-help">{{ t("destinations.test.nfsHelp") }}</p>
        <div
          v-if="presentedKey"
          class="space-y-2 rounded-lg border border-border p-3 text-sm"
          data-testid="dest-host-key"
        >
          <p class="font-medium">{{ t("destinations.form.hostKey.title") }}</p>
          <p class="text-muted-foreground">{{ t("destinations.form.hostKey.intro") }}</p>
          <p>
            <span class="text-muted-foreground">{{ t("destinations.form.hostKey.fingerprint") }}:</span>
            <span class="font-mono text-xs break-all" data-testid="dest-fingerprint"> {{ testResult?.host_key_fingerprint }}</span>
          </p>
          <label class="flex items-start gap-2">
            <input v-model="trustKey" type="checkbox" class="mt-0.5 size-4 accent-primary" data-testid="dest-trust-key" />
            <span>{{ t("destinations.form.hostKey.trust") }}</span>
          </label>
        </div>
      </div>

      <UiAlert v-if="formError" variant="error" data-testid="dest-form-error">
        {{ formError }}
      </UiAlert>

      <div class="flex justify-end gap-2">
        <UiButton variant="secondary" @click="open = false">{{ t("common.cancel") }}</UiButton>
        <UiButton type="submit" data-testid="dest-submit">{{ t("destinations.form.save") }}</UiButton>
      </div>
    </form>
  </UiDialog>

  <StepUpDialog v-model:open="stepUpOpen" mode="run" :summary="summary" :action="save" :confirm-label="t('destinations.form.save')" />
</template>
