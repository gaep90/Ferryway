<script setup lang="ts">
import { Download, KeyRound, RefreshCw, ShieldAlert } from "@lucide/vue";
import { computed, onBeforeUnmount, reactive, ref } from "vue";
import { useI18n } from "vue-i18n";
import { ApiError } from "@/api/client";
import { setupApi } from "@/api/endpoints";
import BrandIllustration from "@/components/BrandIllustration.vue";
import CopyButton from "@/components/CopyButton.vue";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiButton from "@/components/ui/UiButton.vue";
import UiInput from "@/components/ui/UiInput.vue";
import { saveBlob } from "@/lib/download";
import { keyGroups } from "@/lib/otp";
import { useSetupError } from "./useSetupError";

const props = defineProps<{ setupCode: string; resumeConfirm: boolean; knownGroups: number[] | null }>();
const emit = defineEmits<{ next: []; codeRejected: [] }>();
const { t } = useI18n();
const { error, handle } = useSetupError(() => emit("codeRejected"));

type Phase = "intro" | "show" | "confirm";
const phase = ref<Phase>(props.resumeConfirm && props.knownGroups ? "confirm" : "intro");
const resumed = ref(props.resumeConfirm);
// The key text lives only in this component and is wiped when the step ends.
const keyText = ref("");
const confirmGroups = ref<number[]>(props.knownGroups ?? []);
const stored = ref(false);
const typed = reactive<Record<number, string>>({});
const typedErrors = reactive<Record<number, string>>({});
const busy = ref(false);

const groups = computed(() => keyGroups(keyText.value));

function wipe() {
  keyText.value = "";
  for (const k of Object.keys(typed)) delete typed[Number(k)];
}
onBeforeUnmount(wipe);

async function generate(replace = false) {
  error.value = "";
  busy.value = true;
  try {
    const res = await setupApi.createMasterKey(props.setupCode, replace);
    wipe();
    stored.value = false;
    resumed.value = false;
    keyText.value = res.master_key;
    confirmGroups.value = res.confirm_groups;
    phase.value = "show";
  } catch (err) {
    if (err instanceof ApiError && err.status === 409 && err.code !== "wrong_step") {
      resumed.value = true;
      if (confirmGroups.value.length) phase.value = "confirm";
      else error.value = t("errors.masterKeyExists");
    } else handle(err);
  } finally {
    busy.value = false;
  }
}

/** The key alone, so that the whole file can be pasted when an installation is restored. */
function download() {
  saveBlob(new Blob([`${keyText.value}\n`], { type: "text/plain" }), "ferryway-master-key.txt");
}

function toConfirm() {
  for (const i of confirmGroups.value) typed[i] = "";
  phase.value = "confirm";
}

async function confirm() {
  error.value = "";
  let ok = true;
  for (const i of confirmGroups.value) {
    const value = (typed[i] ?? "").trim();
    typedErrors[i] = value ? "" : t("errors.required");
    if (!value) ok = false;
  }
  if (!ok) return;
  busy.value = true;
  try {
    const body: Record<string, string> = {};
    for (const i of confirmGroups.value) body[String(i)] = (typed[i] ?? "").trim().toUpperCase();
    await setupApi.confirmMasterKey(props.setupCode, body);
    wipe();
    emit("next");
  } catch (err) {
    if (err instanceof ApiError && err.code === "master_key_missing") {
      // The key file was deleted on the server: create a new key from the start of the step.
      wipe();
      resumed.value = false;
      confirmGroups.value = [];
      phase.value = "intro";
    }
    handle(err, { 400: "errors.keyMismatch", 422: "errors.keyMismatch" });
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <div class="space-y-5">
    <template v-if="phase === 'intro'">
      <BrandIllustration name="setup-master-key" class="mx-auto hidden w-72 sm:block" />
      <p class="text-sm text-foreground-soft">{{ t("setup.masterKey.intro") }}</p>
      <ul class="list-disc space-y-1 pl-5 text-sm text-foreground-soft">
        <li>{{ t("setup.masterKey.point1") }}</li>
        <li>{{ t("setup.masterKey.point2") }}</li>
        <li>{{ t("setup.masterKey.point3") }}</li>
      </ul>
      <UiAlert v-if="error" variant="error">{{ error }}</UiAlert>
      <UiButton :loading="busy" data-testid="mk-generate" @click="generate()">
        <KeyRound class="size-4" aria-hidden="true" />
        {{ t("setup.masterKey.generate") }}
      </UiButton>
    </template>

    <template v-else-if="phase === 'show'">
      <UiAlert variant="warning" :title="t('setup.masterKey.onceTitle')">{{ t("setup.masterKey.once") }}</UiAlert>
      <ol
        class="grid grid-cols-3 gap-2 rounded-lg border border-border bg-muted p-4 sm:grid-cols-5"
        :aria-label="t('setup.masterKey.keyLabel')"
        data-testid="mk-groups"
      >
        <li v-for="(g, i) in groups" :key="i" class="flex flex-col items-center">
          <span class="text-[0.65rem] text-muted-foreground">{{ i + 1 }}</span>
          <span class="font-mono text-base font-semibold tracking-widest">{{ g }}</span>
        </li>
      </ol>
      <div class="flex flex-wrap items-start gap-2">
        <CopyButton :text="keyText" :label="t('setup.masterKey.copy')" />
        <UiButton variant="secondary" size="sm" data-testid="mk-download" @click="download">
          <Download class="size-4" aria-hidden="true" />
          {{ t("setup.masterKey.download") }}
        </UiButton>
      </div>
      <p class="text-xs text-muted-foreground">{{ t("setup.masterKey.downloadHint") }}</p>
      <label class="flex items-start gap-2 text-sm">
        <input v-model="stored" type="checkbox" class="mt-0.5 size-4 accent-primary" data-testid="mk-ack" />
        <span>{{ t("setup.masterKey.ack") }}</span>
      </label>
      <UiButton :disabled="!stored" data-testid="mk-to-confirm" @click="toConfirm">{{ t("setup.masterKey.toConfirm") }}</UiButton>
    </template>

    <template v-else>
      <UiAlert v-if="resumed" variant="info">{{ t("setup.masterKey.resumed") }}</UiAlert>
      <p class="text-sm text-foreground-soft">{{ t("setup.masterKey.confirmIntro") }}</p>
      <form class="space-y-4" novalidate @submit.prevent="confirm">
        <UiAlert v-if="error" variant="error">{{ error }}</UiAlert>
        <div class="grid gap-4 sm:grid-cols-2">
          <UiInput
            v-for="i in confirmGroups"
            :key="i"
            :model-value="typed[i] ?? ''"
            :label="t('setup.masterKey.groupInput', { n: i })"
            :error="typedErrors[i] ?? ''"
            mono
            autocomplete="off"
            autocapitalize="characters"
            spellcheck="false"
            maxlength="8"
            :data-testid="`mk-group-${i}`"
            @update:model-value="(v: string) => (typed[i] = v)"
          />
        </div>
        <div class="flex flex-wrap gap-2">
          <UiButton type="submit" :loading="busy" data-testid="mk-confirm">
            <ShieldAlert class="size-4" aria-hidden="true" />
            {{ t("setup.masterKey.confirmSubmit") }}
          </UiButton>
          <UiButton variant="secondary" :disabled="busy" data-testid="mk-regenerate" @click="generate(true)">
            <RefreshCw class="size-4" aria-hidden="true" />
            {{ t("setup.masterKey.regenerate") }}
          </UiButton>
        </div>
        <p class="text-xs text-muted-foreground">{{ t("setup.masterKey.regenerateHint") }}</p>
      </form>
    </template>
  </div>
</template>
