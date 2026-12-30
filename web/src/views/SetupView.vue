<script setup lang="ts">
import { Circle, CircleCheck, CircleDot } from "@lucide/vue";
import { computed, onBeforeUnmount, onMounted, ref } from "vue";
import { useI18n } from "vue-i18n";
import { useRouter } from "vue-router";
import type { SetupAdminResponse } from "@/api/types";
import BrandIllustration from "@/components/BrandIllustration.vue";
import BareLayout from "@/components/BareLayout.vue";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiButton from "@/components/ui/UiButton.vue";
import { resumePoint, stepNumber, WIZARD_STEPS, type ResumePoint, type WizardStep } from "@/lib/setupSteps";
import { useSetupStore } from "@/stores/setup";
import StepAdmin from "./setup/StepAdmin.vue";
import StepFinish from "./setup/StepFinish.vue";
import StepGlobals from "./setup/StepGlobals.vue";
import StepMasterKey from "./setup/StepMasterKey.vue";
import StepRecovery from "./setup/StepRecovery.vue";
import StepSetupCode from "./setup/StepSetupCode.vue";
import StepTotp from "./setup/StepTotp.vue";
import RestoreInstallation from "./setup/RestoreInstallation.vue";

const { t } = useI18n();
const router = useRouter();
const setup = useSetupStore();

const loading = ref(true);
const loadFailed = ref(false);
const step = ref<WizardStep>("code");
const resume = ref<ResumePoint>({ step: "admin", masterKeyConfirm: false });
const finished = ref(false);
const codeRejected = ref(false);
/** "Restore an existing installation" replaces the steps (stage 11). */
const restoring = ref(false);

// One-time values of the wizard. Kept in this component only and wiped when the step that shows them ends.
const setupCode = ref("");
const enrol = ref<SetupAdminResponse | null>(null);
const recoveryCodes = ref<string[]>([]);

const current = computed(() => stepNumber(step.value));
const resumeLabel = computed(() =>
  resume.value.step === "admin" ? null : `${stepNumber(resume.value.step)} – ${t(`setup.steps.${resume.value.step}`)}`,
);

async function load() {
  loading.value = true;
  const status = await setup.load(true);
  loading.value = false;
  loadFailed.value = status === null;
  if (status?.mode === "ready") {
    await router.replace({ name: "login" });
    return;
  }
  resume.value = resumePoint(status);
}
onMounted(load);

function wipe() {
  setupCode.value = "";
  enrol.value = null;
  recoveryCodes.value = [];
}
onBeforeUnmount(wipe);

function onCode(code: string) {
  setupCode.value = code;
  codeRejected.value = false;
  step.value = resume.value.step;
}

function onCodeRejected() {
  setupCode.value = "";
  codeRejected.value = true;
  restoring.value = false;
  step.value = "code";
}

function onRestore(code: string) {
  setupCode.value = code;
  codeRejected.value = false;
  restoring.value = true;
}

function onRestoreBack() {
  setupCode.value = "";
  restoring.value = false;
  step.value = "code";
}

function onRestored() {
  setupCode.value = "";
  setup.markReady();
}

function onAdmin(data: SetupAdminResponse) {
  enrol.value = data;
  resume.value = { step: "totp", masterKeyConfirm: false };
  step.value = "totp";
}

function onTotp(codes: string[]) {
  enrol.value = null;
  recoveryCodes.value = codes;
  resume.value = { step: "masterKey", masterKeyConfirm: false };
  step.value = "recovery";
}

function onRecoveryDone() {
  recoveryCodes.value = [];
  step.value = "masterKey";
}

function go(next: WizardStep) {
  resume.value = { step: next, masterKeyConfirm: false };
  step.value = next;
}

function onFinished() {
  finished.value = true;
  setupCode.value = "";
  setup.markReady();
}

function stepState(s: WizardStep): "done" | "current" | "upcoming" {
  if (finished.value) return "done";
  const n = stepNumber(s);
  return n < current.value ? "done" : n === current.value ? "current" : "upcoming";
}
</script>

<template>
  <BareLayout wide>
    <h1 class="text-2xl font-semibold">{{ t("setup.title") }}</h1>
    <p class="mt-1 text-sm text-muted-foreground">{{ t("setup.subtitle") }}</p>

    <div v-if="loadFailed" class="mt-6 space-y-4">
      <BrandIllustration name="server-error" class="mx-auto w-48 sm:w-72" />
      <UiAlert variant="error">
        <p>{{ t("errors.statusFailed") }}</p>
        <UiButton class="mt-3" variant="secondary" size="sm" @click="load">{{ t("common.retry") }}</UiButton>
      </UiAlert>
    </div>

    <section
      v-else-if="!loading && restoring"
      class="mt-6 rounded-xl border border-border bg-card p-5 shadow-sm sm:p-6"
      aria-labelledby="step-title"
    >
      <h2 id="step-title" class="mb-4 text-xl font-semibold" data-testid="step-title">{{ t("recovery.title") }}</h2>
      <RestoreInstallation
        :setup-code="setupCode"
        @back="onRestoreBack"
        @code-rejected="onCodeRejected"
        @restored="onRestored"
        @sign-in="router.push({ name: 'login' })"
      />
    </section>

    <div v-else-if="!loading" class="mt-6 grid gap-6 md:grid-cols-[13rem_1fr]">
      <nav :aria-label="t('setup.stepsLabel')">
        <ol class="flex gap-1 overflow-x-auto md:flex-col md:gap-0.5">
          <li
            v-for="s in WIZARD_STEPS"
            :key="s"
            :aria-current="stepState(s) === 'current' ? 'step' : undefined"
            :class="[
              'flex shrink-0 items-center gap-2 rounded-md px-2 py-1.5 text-sm',
              stepState(s) === 'current' ? 'bg-primary-soft font-semibold text-primary-ink' : '',
              stepState(s) === 'upcoming' ? 'text-muted-foreground' : '',
            ]"
          >
            <CircleCheck v-if="stepState(s) === 'done'" class="size-4 text-success" aria-hidden="true" />
            <CircleDot v-else-if="stepState(s) === 'current'" class="size-4" aria-hidden="true" />
            <Circle v-else class="size-4" aria-hidden="true" />
            <span :class="stepState(s) === 'current' ? '' : 'sr-only md:not-sr-only'">
              {{ stepNumber(s) }}. {{ t(`setup.steps.${s}`) }}
            </span>
            <span class="sr-only">({{ t(`setup.state.${stepState(s)}`) }})</span>
          </li>
        </ol>
      </nav>

      <section
        class="rounded-xl border border-border bg-card p-5 shadow-sm sm:p-6"
        aria-labelledby="step-title"
      >
        <p class="text-xs font-medium tracking-wide text-muted-foreground uppercase">
          {{ t("setup.stepOf", { current, total: WIZARD_STEPS.length }) }}
        </p>
        <h2 id="step-title" class="mt-1 mb-4 text-xl font-semibold" data-testid="step-title">
          {{ t(`setup.steps.${step}`) }}
        </h2>
        <StepSetupCode
          v-if="step === 'code'"
          :resume-label="resumeLabel"
          :rejected="codeRejected"
          @next="onCode"
          @restore="onRestore"
        />
        <StepAdmin v-else-if="step === 'admin'" :setup-code="setupCode" @next="onAdmin" @code-rejected="onCodeRejected" />
        <StepTotp
          v-else-if="step === 'totp'"
          :setup-code="setupCode"
          :enrol="enrol"
          @next="onTotp"
          @recreate="go('admin')"
          @code-rejected="onCodeRejected"
        />
        <StepRecovery v-else-if="step === 'recovery'" :codes="recoveryCodes" @next="onRecoveryDone" />
        <StepMasterKey
          v-else-if="step === 'masterKey'"
          :setup-code="setupCode"
          :resume-confirm="resume.masterKeyConfirm"
          :known-groups="setup.status?.confirm_groups ?? null"
          @next="go('globals')"
          @code-rejected="onCodeRejected"
        />
        <StepGlobals
          v-else-if="step === 'globals'"
          :setup-code="setupCode"
          :agent-host="setup.status?.agent_host ?? null"
          :agent-port="setup.status?.agent_port ?? null"
          @next="go('finish')" @code-rejected="onCodeRejected" />
        <StepFinish
          v-else
          :setup-code="setupCode"
          @finished="onFinished"
          @code-rejected="onCodeRejected"
          @sign-in="router.push({ name: 'login' })"
        />
      </section>
    </div>
  </BareLayout>
</template>
