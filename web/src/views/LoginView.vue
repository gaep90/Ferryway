<script setup lang="ts">
import { ArrowLeft, KeyRound, LogIn } from "@lucide/vue";
import { computed, onBeforeUnmount, onMounted, reactive, ref } from "vue";
import { useI18n } from "vue-i18n";
import { useRoute, useRouter } from "vue-router";
import { ApiError } from "@/api/client";
import { authApi, oidcApi } from "@/api/endpoints";
import type { LoginResponse, Me } from "@/api/types";
import BareLayout from "@/components/BareLayout.vue";
import BrandIllustration from "@/components/BrandIllustration.vue";
import CodeField from "@/components/CodeField.vue";
import RecoveryCodesPanel from "@/components/RecoveryCodesPanel.vue";
import TotpEnrolment from "@/components/TotpEnrolment.vue";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiButton from "@/components/ui/UiButton.vue";
import UiInput from "@/components/ui/UiInput.vue";
import { errorKey } from "@/lib/errors";
import { cleanCode, isRecoveryCode, isTotp } from "@/lib/otp";
import { browser, rememberReturn, takeReturn } from "@/lib/oidc";
import { safeRedirect } from "@/lib/redirect";
import { useAuthStore } from "@/stores/auth";
import { useSetupStore } from "@/stores/setup";

type Phase = "password" | "code" | "enrol" | "recovery";

const { t } = useI18n();
const route = useRoute();
const router = useRouter();
const auth = useAuthStore();
const setup = useSetupStore();

const phase = ref<Phase>("password");
const form = reactive({ username: "", password: "" });
const fieldErrors = reactive({ username: "", password: "", code: "" });
const error = ref("");
const busy = ref(false);
// Per-attempt values; cleared as soon as they are used and when leaving the page.
const challenge = ref<LoginResponse | null>(null);
const code = ref("");
const useRecovery = ref(false);
const recoveryCodes = ref<string[]>([]);
const pendingUser = ref<Me | null>(null);

const notice = computed(() => {
  if (route.query.expired) return t("login.expired");
  if (route.query.signedOut) return t("login.signedOut");
  return "";
});

// Sign-in with an external account: it replaces the password, the code stays.
const provider = ref<string | null>(null);
const leaving = ref(false);
let returnTo: unknown = route.query.redirect;

onMounted(async () => {
  if (route.name === "login-oidc") await comeBack();
  try {
    provider.value = await oidcApi.provider();
  } catch {
    // The password form is enough; a central that does not answer is reported above.
  }
});

async function leave() {
  error.value = "";
  leaving.value = true;
  try {
    const url = await oidcApi.start();
    rememberReturn(route.query.redirect);
    browser.go(url);
  } catch (err) {
    error.value = t(errorKey(err, "login"));
    leaving.value = false;
  }
}

async function comeBack() {
  const { code: answer, state } = route.query;
  returnTo = takeReturn();
  // Spent codes do not stay in the address bar nor in the history.
  await router.replace({ name: "login-oidc" });
  if (typeof answer !== "string" || typeof state !== "string") {
    error.value = t("errors.oidcRefused");
    return;
  }
  busy.value = true;
  try {
    const back = await oidcApi.comeBack(answer, state);
    if (back.purpose === "linked" || !back.challenge_id) {
      await auth.fetchMe();
      await router.replace({ name: "security", query: { linked: "1" } });
      return;
    }
    challenge.value = { challenge_id: back.challenge_id, purpose: back.purpose, otpauth: back.otpauth ?? undefined };
    phase.value = back.purpose === "enrol" ? "enrol" : "code";
  } catch (err) {
    error.value = t(errorKey(err, "login"));
  } finally {
    busy.value = false;
  }
}

onBeforeUnmount(() => {
  form.password = "";
  code.value = "";
  challenge.value = null;
  recoveryCodes.value = [];
});

function restart(message = "") {
  phase.value = "password";
  challenge.value = null;
  code.value = "";
  useRecovery.value = false;
  form.password = "";
  error.value = message;
}

async function submitPassword() {
  error.value = "";
  fieldErrors.username = form.username.trim() ? "" : t("errors.required");
  fieldErrors.password = form.password ? "" : t("errors.required");
  if (fieldErrors.username || fieldErrors.password) return;
  busy.value = true;
  try {
    challenge.value = await authApi.login(form.username.trim(), form.password);
    form.password = "";
    code.value = "";
    phase.value = challenge.value.purpose === "enrol" ? "enrol" : "code";
  } catch (err) {
    form.password = "";
    error.value = t(errorKey(err, "login"));
  } finally {
    busy.value = false;
  }
}

async function submitCode() {
  error.value = "";
  const recovery = useRecovery.value && phase.value === "code";
  const valid = recovery ? isRecoveryCode(code.value) : isTotp(code.value);
  fieldErrors.code = valid ? "" : t(recovery ? "errors.recoveryFormat" : "errors.codeFormat");
  if (!valid || !challenge.value) return;
  busy.value = true;
  try {
    const value = recovery ? code.value.trim() : cleanCode(code.value);
    const res = await authApi.mfa(challenge.value.challenge_id, value);
    challenge.value = null;
    code.value = "";
    if (res.recovery_codes?.length) {
      pendingUser.value = res.user;
      recoveryCodes.value = res.recovery_codes;
      phase.value = "recovery";
      return;
    }
    await complete(res.user);
  } catch (err) {
    code.value = "";
    const key = errorKey(err, "mfa");
    if (key === "errors.challengeExpired" || (err instanceof ApiError && err.status === 423)) restart(t(key));
    else error.value = t(key);
  } finally {
    busy.value = false;
  }
}

async function complete(user: Me) {
  recoveryCodes.value = [];
  pendingUser.value = null;
  auth.setUser(user);
  await router.replace(safeRedirect(returnTo));
}

function toggleRecovery() {
  useRecovery.value = !useRecovery.value;
  code.value = "";
  fieldErrors.code = "";
}
</script>

<template>
  <BareLayout :wide="phase === 'enrol' || phase === 'recovery'">
    <section
      class="rounded-xl border border-border bg-card p-6 shadow-sm"
      aria-labelledby="login-title"
    >
      <h1 id="login-title" class="text-xl font-semibold" data-testid="login-title">
        {{ t(`login.titles.${phase}`) }}
      </h1>

      <div class="mt-4 space-y-4">
        <UiAlert v-if="setup.failed" variant="error">{{ t("errors.statusFailed") }}</UiAlert>
        <UiAlert v-if="notice && phase === 'password' && !error" variant="info">{{ notice }}</UiAlert>
        <UiAlert v-if="error" variant="error" data-testid="login-error">{{ error }}</UiAlert>

        <form v-if="phase === 'password'" class="space-y-4" novalidate @submit.prevent="submitPassword">
          <UiInput
            v-model="form.username"
            :label="t('login.username')"
            :error="fieldErrors.username"
            autocomplete="username"
            autocapitalize="none"
            spellcheck="false"
            data-testid="login-username"
          />
          <UiInput
            v-model="form.password"
            type="password"
            :label="t('login.password')"
            :error="fieldErrors.password"
            autocomplete="current-password"
            data-testid="login-password"
          />
          <UiButton type="submit" class="w-full" :loading="busy" data-testid="login-submit">{{ t("common.continue") }}</UiButton>
          <UiButton
            v-if="provider"
            variant="secondary"
            class="w-full"
            :loading="leaving"
            data-testid="login-oidc"
            @click="leave"
          >
            <KeyRound class="size-4" aria-hidden="true" />
            {{ t("login.oidc", { name: provider }) }}
          </UiButton>
        </form>

        <template v-else-if="phase === 'code' || phase === 'enrol'">
          <template v-if="phase === 'enrol'">
            <p class="text-sm text-foreground-soft">{{ t("login.enrolIntro") }}</p>
            <TotpEnrolment v-if="challenge?.otpauth" :otpauth="challenge.otpauth" />
            <UiAlert v-else variant="error">{{ t("errors.enrolMissing") }}</UiAlert>
          </template>
          <p v-else class="text-sm text-foreground-soft">
            {{ useRecovery ? t("login.recoveryIntro") : t("login.codeIntro") }}
          </p>
          <form class="space-y-4" novalidate @submit.prevent="submitCode">
            <CodeField
              v-model="code"
              :recovery="useRecovery && phase === 'code'"
              :label="useRecovery && phase === 'code' ? t('login.recoveryLabel') : t('enrol.codeLabel')"
              :hint="useRecovery && phase === 'code' ? t('login.recoveryHint') : ''"
              :error="fieldErrors.code"
            />
            <UiButton type="submit" class="w-full" :loading="busy" data-testid="code-submit">
              <LogIn class="size-4" aria-hidden="true" />
              {{ phase === "enrol" ? t("login.enrolSubmit") : t("login.verify") }}
            </UiButton>
          </form>
          <div class="flex flex-wrap justify-between gap-2 text-sm">
            <button
              v-if="phase === 'code'"
              type="button"
              class="text-primary underline underline-offset-2"
              data-testid="toggle-recovery"
              @click="toggleRecovery"
            >
              {{ useRecovery ? t("login.useTotp") : t("login.useRecovery") }}
            </button>
            <button type="button" class="inline-flex items-center gap-1 text-muted-foreground" @click="restart()">
              <ArrowLeft class="size-4" aria-hidden="true" />
              {{ t("login.startOver") }}
            </button>
          </div>
        </template>

        <template v-else>
          <p class="text-sm text-foreground-soft">{{ t("login.recoveryCodesIntro") }}</p>
          <RecoveryCodesPanel :codes="recoveryCodes" @done="pendingUser && complete(pendingUser)" />
        </template>
      </div>
    </section>
    <!-- Large screens only; the central not answering gets its own picture. -->
    <template v-if="phase === 'password' || phase === 'code'" #aside>
      <BrandIllustration v-if="!setup.failed" name="login" fill />
      <div v-else class="flex h-full items-center justify-center p-12">
        <BrandIllustration name="server-error" class="w-full max-w-lg" />
      </div>
    </template>
  </BareLayout>
</template>
