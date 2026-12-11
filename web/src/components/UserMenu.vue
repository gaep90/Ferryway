<script setup lang="ts">
import { Check, ChevronsUpDown, Languages, LogOut, Palette } from "@lucide/vue";
import {
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuItemIndicator,
  DropdownMenuLabel,
  DropdownMenuPortal,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuRoot,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "reka-ui";
import { computed } from "vue";
import { useI18n } from "vue-i18n";
import { useRouter } from "vue-router";
import { isLocale, languageName, SUPPORTED_LOCALES, useLocale } from "@/i18n";
import { setTheme, THEME_PREFS, themePref, type ThemePref } from "@/lib/theme";
import { useAuthStore } from "@/stores/auth";
import RoleBadge from "./RoleBadge.vue";

withDefaults(defineProps<{ collapsed?: boolean }>(), { collapsed: false });

const { t } = useI18n();
const auth = useAuthStore();
const router = useRouter();
const { locale, setLocale } = useLocale();

const initial = computed(() => (auth.user?.username ?? "?").slice(0, 1).toUpperCase());
const themeLabels = computed<Record<ThemePref, string>>(() => ({
  system: t("theme.system"),
  light: t("theme.light"),
  dark: t("theme.dark"),
}));

async function chooseLanguage(value: unknown) {
  if (!isLocale(value) || value === locale.value) return;
  setLocale(value);
  try {
    // Saved on the account, like the choice on the Settings page.
    await auth.setLanguage(value);
  } catch {
    // The language still applies to this page; Settings reports errors when saving there.
  }
}

function chooseTheme(value: unknown) {
  if (THEME_PREFS.includes(value as ThemePref)) setTheme(value as ThemePref);
}

async function signOut() {
  await auth.logout();
  await router.push({ name: "login", query: { signedOut: "1" } });
}

const itemClass =
  "relative flex cursor-default items-center gap-2 rounded-md py-1.5 pr-2 pl-8 text-sm outline-none select-none data-[highlighted]:bg-accent data-[highlighted]:text-foreground";
const labelClass = "flex items-center gap-2 px-2 pt-2 pb-1 text-xs font-semibold tracking-wide text-muted-foreground uppercase";
</script>

<template>
  <DropdownMenuRoot v-if="auth.user">
    <DropdownMenuTrigger
      :class="[
        'flex w-full items-center gap-2.5 rounded-lg p-2 text-left text-sm hover:bg-accent data-[state=open]:bg-accent',
        collapsed ? 'justify-center' : '',
      ]"
      :title="collapsed ? auth.user.username : undefined"
      data-testid="user-menu"
    >
      <span
        class="inline-flex size-8 shrink-0 items-center justify-center rounded-full bg-primary-soft font-semibold text-primary-ink"
        aria-hidden="true"
      >
        {{ initial }}
      </span>
      <span :class="collapsed ? 'sr-only' : 'min-w-0 flex-1'">
        <span class="block truncate font-medium">{{ auth.user.username }}</span>
        <span class="sr-only">, {{ t("nav.accountMenu") }}</span>
      </span>
      <ChevronsUpDown v-if="!collapsed" class="size-4 shrink-0 text-muted-foreground" aria-hidden="true" />
    </DropdownMenuTrigger>
    <DropdownMenuPortal>
      <DropdownMenuContent
        :side="collapsed ? 'right' : 'top'"
        align="start"
        :side-offset="6"
        class="z-50 w-64 rounded-xl border border-border bg-card p-1.5 text-foreground shadow-xl"
        data-testid="user-menu-content"
      >
        <div class="space-y-1.5 px-2 pt-1.5 pb-2">
          <p class="text-sm">{{ t("account.signedInAs", { user: auth.user.username }) }}</p>
          <RoleBadge :role="auth.user.role" />
        </div>
        <DropdownMenuSeparator class="-mx-1.5 my-1 h-px bg-border" />
        <DropdownMenuLabel :class="labelClass">
          <Languages class="size-3.5" aria-hidden="true" />{{ t("language.label") }}
        </DropdownMenuLabel>
        <DropdownMenuRadioGroup :model-value="locale" @update:model-value="chooseLanguage">
          <DropdownMenuRadioItem v-for="l in SUPPORTED_LOCALES" :key="l" :value="l" :class="itemClass" :data-testid="`menu-lang-${l}`">
            <DropdownMenuItemIndicator class="absolute left-2 inline-flex">
              <Check class="size-4" aria-hidden="true" />
            </DropdownMenuItemIndicator>
            <span :lang="l">{{ languageName(l) }}</span>
          </DropdownMenuRadioItem>
        </DropdownMenuRadioGroup>
        <DropdownMenuSeparator class="-mx-1.5 my-1 h-px bg-border" />
        <DropdownMenuLabel :class="labelClass">
          <Palette class="size-3.5" aria-hidden="true" />{{ t("theme.label") }}
        </DropdownMenuLabel>
        <DropdownMenuRadioGroup :model-value="themePref" @update:model-value="chooseTheme">
          <DropdownMenuRadioItem v-for="p in THEME_PREFS" :key="p" :value="p" :class="itemClass" :data-testid="`menu-theme-${p}`">
            <DropdownMenuItemIndicator class="absolute left-2 inline-flex">
              <Check class="size-4" aria-hidden="true" />
            </DropdownMenuItemIndicator>
            {{ themeLabels[p] }}
          </DropdownMenuRadioItem>
        </DropdownMenuRadioGroup>
        <DropdownMenuSeparator class="-mx-1.5 my-1 h-px bg-border" />
        <DropdownMenuItem :class="itemClass" data-testid="menu-sign-out" @select="signOut">
          <LogOut class="absolute left-2 size-4" aria-hidden="true" />
          {{ t("common.signOut") }}
        </DropdownMenuItem>
      </DropdownMenuContent>
    </DropdownMenuPortal>
  </DropdownMenuRoot>
</template>
