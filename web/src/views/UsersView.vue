<script setup lang="ts">
import { Ban, CircleCheck, Clock, KeyRound, RotateCcw, ShieldCheck, Unlink, UserCheck, UserPlus, UserX } from "@lucide/vue";
import { onMounted, reactive, ref, watch } from "vue";
import { useI18n } from "vue-i18n";
import { oidcApi, usersApi } from "@/api/endpoints";
import type { Language, Role, User } from "@/api/types";
import ApiTokenSettings from "@/components/settings/ApiTokenSettings.vue";
import OidcSettings from "@/components/settings/OidcSettings.vue";
import RoleBadge from "@/components/RoleBadge.vue";
import StepUpDialog from "@/components/StepUpDialog.vue";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiBadge from "@/components/ui/UiBadge.vue";
import UiButton from "@/components/ui/UiButton.vue";
import UiDialog from "@/components/ui/UiDialog.vue";
import UiInput from "@/components/ui/UiInput.vue";
import UiSelect from "@/components/ui/UiSelect.vue";
import { languageName, SUPPORTED_LOCALES, useLocale } from "@/i18n";
import { errorKey, type ErrorContext } from "@/lib/errors";
import { formatDateTime } from "@/lib/format";
import { isUsername, MIN_PASSWORD_LENGTH } from "@/lib/policy";
import { useAuthStore } from "@/stores/auth";

const { t } = useI18n();
const { locale } = useLocale();
const auth = useAuthStore();

const users = ref<User[]>([]);
const loading = ref(true);
const loadError = ref("");
const success = ref("");

async function load() {
  loading.value = true;
  loadError.value = "";
  try {
    users.value = await usersApi.list();
  } catch (err) {
    loadError.value = t(errorKey(err));
  } finally {
    loading.value = false;
  }
}
onMounted(load);

const roleOptions = () => (["admin", "observer"] as const).map((r) => ({ value: r, label: t(`roles.${r}`) }));
const languageOptions = () => SUPPORTED_LOCALES.map((l) => ({ value: l, label: languageName(l) }));
const isSelf = (u: User) => u.id === auth.user?.id;

// Step-up dialog shared by every sensitive action.
const stepUp = reactive({
  open: false,
  summary: "",
  confirmLabel: "",
  danger: false,
  context: "generic" as ErrorContext,
  success: "",
  action: async (_code: string): Promise<void> => {},
});

// The pending action may hold a new user's password: drop it once the dialog closes.
watch(
  () => stepUp.open,
  (open) => {
    if (!open) stepUp.action = async () => {};
  },
);

function askStepUp(opts: {
  summary: string;
  confirmLabel: string;
  danger?: boolean;
  context?: ErrorContext;
  success: string;
  action: (code: string) => Promise<void>;
}) {
  success.value = "";
  Object.assign(stepUp, { danger: false, context: "generic", ...opts, open: true });
}

async function onStepUpDone() {
  success.value = stepUp.success;
  await load();
}

// New user
const createOpen = ref(false);
const draft = reactive({ username: "", password: "", role: "observer" as string, language: "en" as string });
const draftErrors = reactive({ username: "", password: "" });

function openCreate() {
  Object.assign(draft, { username: "", password: "", role: "observer", language: locale.value });
  Object.assign(draftErrors, { username: "", password: "" });
  createOpen.value = true;
}

function submitCreate() {
  const username = draft.username.trim();
  draftErrors.username = !username ? t("errors.required") : isUsername(username) ? "" : t("errors.usernameFormat");
  draftErrors.password =
    draft.password.length >= MIN_PASSWORD_LENGTH ? "" : t("errors.passwordTooShort", { min: MIN_PASSWORD_LENGTH });
  if (draftErrors.username || draftErrors.password) return;
  const user = {
    username: draft.username.trim(),
    password: draft.password,
    role: draft.role as Role,
    language: draft.language as Language,
  };
  draft.password = "";
  createOpen.value = false;
  const names = { user: user.username, role: t(`roles.${user.role}`) };
  askStepUp({
    summary: t("users.confirm.create", names),
    confirmLabel: t("users.create.confirm"),
    context: "createUser",
    success: t("users.done.created", names),
    action: async (code) => {
      await usersApi.create(user, code);
    },
  });
}

// Role change
const roleOpen = ref(false);
const roleTarget = ref<User | null>(null);
const newRole = ref<string>("observer");

function openRole(u: User) {
  roleTarget.value = u;
  newRole.value = u.role === "admin" ? "observer" : "admin";
  roleOpen.value = true;
}

function submitRole() {
  const target = roleTarget.value;
  if (!target) return;
  roleOpen.value = false;
  if (newRole.value === target.role) return;
  const role = newRole.value as Role;
  const names = { user: target.username, role: t(`roles.${role}`) };
  askStepUp({
    summary: t("users.confirm.role", names),
    confirmLabel: t("users.actions.changeRole"),
    success: t("users.done.role", names),
    action: async (code) => {
      await usersApi.update(target.id, { role }, code);
    },
  });
}

function toggleDisabled(u: User) {
  const disable = !u.disabled;
  const names = { user: u.username };
  askStepUp({
    summary: t(disable ? "users.confirm.disable" : "users.confirm.enable", names),
    confirmLabel: t(disable ? "users.actions.disable" : "users.actions.enable"),
    danger: disable,
    success: t(disable ? "users.done.disabled" : "users.done.enabled", names),
    action: async (code) => {
      await usersApi.update(u.id, { disabled: disable }, code);
    },
  });
}

function resetTotp(u: User) {
  const names = { user: u.username };
  askStepUp({
    summary: t("users.confirm.reset", names),
    confirmLabel: t("users.actions.reset"),
    danger: true,
    success: t("users.done.reset", names),
    action: async (code) => {
      await usersApi.resetTotp(u.id, code);
    },
  });
}

function unlink(u: User) {
  const names = { user: u.username };
  askStepUp({
    summary: t("users.confirm.unlink", names),
    confirmLabel: t("users.actions.unlink"),
    danger: true,
    success: t("users.done.unlinked", names),
    action: async (code) => {
      await oidcApi.unlinkUser(u.id, code);
    },
  });
}
</script>

<template>
  <section class="space-y-5">
    <div class="flex flex-wrap items-end justify-between gap-3">
      <div>
        <h1 class="text-2xl font-semibold">{{ t("nav.users") }}</h1>
        <p class="mt-1 text-sm text-muted-foreground">
          {{ auth.isAdmin ? t("users.intro") : t("users.readOnly") }}
        </p>
      </div>
      <UiButton v-if="auth.isAdmin" data-testid="user-new" @click="openCreate">
        <UserPlus class="size-4" aria-hidden="true" />
        {{ t("users.new") }}
      </UiButton>
    </div>

    <UiAlert v-if="success" variant="success" data-testid="users-success">{{ success }}</UiAlert>
    <UiAlert v-if="loadError" variant="error">
      <p>{{ loadError }}</p>
      <UiButton class="mt-3" variant="secondary" size="sm" @click="load">{{ t("common.retry") }}</UiButton>
    </UiAlert>
    <p v-else-if="loading" role="status" class="text-sm text-muted-foreground">{{ t("common.loading") }}</p>
    <p v-else-if="users.length === 0" class="text-sm text-muted-foreground">{{ t("users.empty") }}</p>

    <div
      v-else
      class="overflow-x-auto rounded-xl border border-border bg-card"
    >
      <table class="w-full min-w-[44rem] text-left text-sm" data-testid="users-table">
        <thead class="border-b border-border text-xs text-muted-foreground uppercase">
          <tr>
            <th scope="col" class="px-4 py-2.5 font-medium">{{ t("users.columns.username") }}</th>
            <th scope="col" class="px-4 py-2.5 font-medium">{{ t("users.columns.role") }}</th>
            <th scope="col" class="px-4 py-2.5 font-medium">{{ t("users.columns.mfa") }}</th>
            <th scope="col" class="px-4 py-2.5 font-medium">{{ t("users.columns.status") }}</th>
            <th scope="col" class="px-4 py-2.5 font-medium">{{ t("users.columns.created") }}</th>
            <th v-if="auth.isAdmin" scope="col" class="px-4 py-2.5 font-medium">
              <span class="sr-only">{{ t("users.columns.actions") }}</span>
            </th>
          </tr>
        </thead>
        <tbody class="divide-y divide-border">
          <tr v-for="u in users" :key="u.id" :data-testid="`user-row-${u.username}`">
            <th scope="row" class="px-4 py-3 font-medium">
              {{ u.username }}
              <span v-if="isSelf(u)" class="ml-1 text-xs font-normal text-muted-foreground">{{ t("users.you") }}</span>
            </th>
            <td class="px-4 py-3"><RoleBadge :role="u.role" /></td>
            <td class="px-4 py-3">
              <UiBadge v-if="u.mfa_enrolled" tone="success" :icon="ShieldCheck">{{ t("users.mfa.on") }}</UiBadge>
              <UiBadge v-else tone="warning" :icon="Clock">{{ t("users.mfa.pending") }}</UiBadge>
            </td>
            <td class="px-4 py-3">
              <UiBadge v-if="u.disabled" tone="danger" :icon="Ban">{{ t("users.status.disabled") }}</UiBadge>
              <UiBadge v-else tone="success" :icon="CircleCheck">{{ t("users.status.active") }}</UiBadge>
            </td>
            <td class="px-4 py-3 whitespace-nowrap text-muted-foreground">
              {{ formatDateTime(u.created_at, locale) }}
            </td>
            <td v-if="auth.isAdmin" class="px-4 py-3">
              <div v-if="!isSelf(u)" class="flex flex-wrap justify-end gap-1.5">
                <UiButton variant="secondary" size="sm" :data-testid="`role-${u.username}`" @click="openRole(u)">
                  <KeyRound class="size-4" aria-hidden="true" />
                  {{ t("users.actions.changeRole") }}
                </UiButton>
                <UiButton variant="secondary" size="sm" :data-testid="`toggle-${u.username}`" @click="toggleDisabled(u)">
                  <UserCheck v-if="u.disabled" class="size-4" aria-hidden="true" />
                  <UserX v-else class="size-4" aria-hidden="true" />
                  {{ u.disabled ? t("users.actions.enable") : t("users.actions.disable") }}
                </UiButton>
                <UiButton variant="secondary" size="sm" :data-testid="`reset-${u.username}`" @click="resetTotp(u)">
                  <RotateCcw class="size-4" aria-hidden="true" />
                  {{ t("users.actions.reset") }}
                </UiButton>
                <UiButton v-if="u.oidc_linked && u.has_password !== false" variant="secondary" size="sm" :data-testid="`unlink-${u.username}`" @click="unlink(u)">
                  <Unlink class="size-4" aria-hidden="true" />
                  {{ t("users.actions.unlink") }}
                </UiButton>
              </div>
              <p v-else class="text-right text-xs text-muted-foreground">{{ t("users.selfHint") }}</p>
            </td>
          </tr>
        </tbody>
      </table>
    </div>

    <UiDialog v-model:open="createOpen" :title="t('users.create.title')" :description="t('users.create.intro')">
      <form class="space-y-4" novalidate @submit.prevent="submitCreate">
        <UiInput
          v-model="draft.username"
          :label="t('users.create.username')"
          :error="draftErrors.username"
          autocomplete="off"
          spellcheck="false"
          data-testid="new-username"
        />
        <UiInput
          v-model="draft.password"
          type="password"
          :label="t('users.create.password')"
          :hint="t('users.create.passwordHint', { min: MIN_PASSWORD_LENGTH })"
          :error="draftErrors.password"
          autocomplete="new-password"
          data-testid="new-password"
        />
        <UiSelect v-model="draft.role" :label="t('users.create.role')" :options="roleOptions()" data-testid="new-role" />
        <UiSelect v-model="draft.language" :label="t('users.create.language')" :options="languageOptions()" />
        <div class="flex justify-end gap-2">
          <UiButton variant="secondary" @click="createOpen = false">{{ t("common.cancel") }}</UiButton>
          <UiButton type="submit" data-testid="new-submit">{{ t("common.continue") }}</UiButton>
        </div>
      </form>
    </UiDialog>

    <UiDialog
      v-model:open="roleOpen"
      :title="t('users.role.title')"
      :description="t('users.role.intro', { user: roleTarget?.username ?? '' })"
    >
      <form class="space-y-4" @submit.prevent="submitRole">
        <fieldset class="space-y-2">
          <legend class="sr-only">{{ t("users.create.role") }}</legend>
          <label v-for="o in roleOptions()" :key="o.value" class="flex items-start gap-2 text-sm">
            <input v-model="newRole" type="radio" name="role" :value="o.value" class="mt-0.5 size-4 accent-primary" />
            <span>
              <span class="font-medium">{{ o.label }}</span>
              <span class="block text-muted-foreground">{{ t(`roles.${o.value}Hint`) }}</span>
            </span>
          </label>
        </fieldset>
        <div class="flex justify-end gap-2">
          <UiButton variant="secondary" @click="roleOpen = false">{{ t("common.cancel") }}</UiButton>
          <UiButton type="submit" data-testid="role-submit">{{ t("common.continue") }}</UiButton>
        </div>
      </form>
    </UiDialog>

    <StepUpDialog
      v-model:open="stepUp.open"
      :summary="stepUp.summary"
      :action="stepUp.action"
      :confirm-label="stepUp.confirmLabel"
      :danger="stepUp.danger"
      :error-context="stepUp.context"
      @done="onStepUpDone"
    />

    <template v-if="auth.isAdmin">
      <OidcSettings class="max-w-3xl" />
      <ApiTokenSettings class="max-w-3xl" />
    </template>
  </section>
</template>
