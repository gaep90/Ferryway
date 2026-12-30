<script setup lang="ts">
import { Monitor, Moon, Sun } from "@lucide/vue";
import { ref } from "vue";
import { useI18n } from "vue-i18n";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiButton from "@/components/ui/UiButton.vue";
import { isLocale, languageName, SUPPORTED_LOCALES, useLocale, type Locale } from "@/i18n";
import { errorKey } from "@/lib/errors";
import { setTheme, THEME_PREFS, themePref, type ThemePref } from "@/lib/theme";
import { useAuthStore } from "@/stores/auth";

/** What the signed-in user chooses for themselves: language, theme, Overview. */
const { t } = useI18n();
const { locale, setLocale } = useLocale();
const auth = useAuthStore();

// Language (stored on the account)
const language = ref<Locale>(isLocale(auth.user?.language) ? auth.user.language : locale.value);
const langBusy = ref(false);
const langMessage = ref<{ ok: boolean; text: string } | null>(null);

async function saveLanguage() {
  langBusy.value = true;
  langMessage.value = null;
  try {
    await auth.setLanguage(language.value);
    setLocale(language.value);
    langMessage.value = { ok: true, text: t("settings.language.saved") };
  } catch (err) {
    langMessage.value = { ok: false, text: t(errorKey(err)) };
  } finally {
    langBusy.value = false;
  }
}

// Theme (this browser only)
const themeIcons: Record<ThemePref, typeof Sun> = { system: Monitor, light: Sun, dark: Moon };
</script>

<template>
  <section class="max-w-3xl space-y-6">
    <div>
      <h1 class="text-2xl font-semibold">{{ t("preferences.title") }}</h1>
      <p class="mt-1 text-sm text-muted-foreground">{{ t("preferences.intro") }}</p>
    </div>

    <section
      class="space-y-4 rounded-xl border border-border bg-card p-5"
      aria-labelledby="lang-title"
    >
      <div>
        <h2 id="lang-title" class="text-lg font-semibold">{{ t("settings.language.title") }}</h2>
        <p class="mt-1 text-sm text-muted-foreground">{{ t("settings.language.intro") }}</p>
      </div>
      <form class="space-y-4" @submit.prevent="saveLanguage">
        <fieldset class="flex flex-wrap gap-4">
          <legend class="sr-only">{{ t("settings.language.title") }}</legend>
          <label v-for="l in SUPPORTED_LOCALES" :key="l" class="flex items-center gap-2 text-sm">
            <input v-model="language" type="radio" name="language" :value="l" class="size-4 accent-primary" />
            {{ languageName(l) }}
          </label>
        </fieldset>
        <UiAlert v-if="langMessage" :variant="langMessage.ok ? 'success' : 'error'">{{ langMessage.text }}</UiAlert>
        <UiButton type="submit" :loading="langBusy" data-testid="language-save">{{ t("common.save") }}</UiButton>
      </form>
    </section>

    <section
      class="space-y-4 rounded-xl border border-border bg-card p-5"
      aria-labelledby="theme-title"
    >
      <div>
        <h2 id="theme-title" class="text-lg font-semibold">{{ t("theme.label") }}</h2>
        <p class="mt-1 text-sm text-muted-foreground">{{ t("settings.theme.intro") }}</p>
      </div>
      <div class="inline-flex flex-wrap gap-1 rounded-lg border border-input p-1" role="group" :aria-label="t('theme.label')">
        <button
          v-for="p in THEME_PREFS"
          :key="p"
          type="button"
          :aria-pressed="themePref === p"
          :class="[
            'inline-flex items-center gap-1.5 rounded-md px-3 py-1.5 text-sm',
            themePref === p
              ? 'bg-primary font-semibold text-primary-foreground'
              : 'text-foreground-soft hover:bg-accent',
          ]"
          @click="setTheme(p)"
        >
          <component :is="themeIcons[p]" class="size-4" aria-hidden="true" />
          {{ t(`theme.${p}`) }}
        </button>
      </div>
    </section>

    <section class="space-y-3 rounded-xl border border-border bg-card p-5" aria-labelledby="overview-title">
      <div>
        <h2 id="overview-title" class="text-lg font-semibold">{{ t("overviewSettings.title") }}</h2>
        <p class="mt-1 text-sm text-muted-foreground">{{ t("overviewSettings.short") }}</p>
      </div>
      <RouterLink :to="{ name: 'settings-overview' }" class="inline-block text-sm font-medium text-primary hover:underline" data-testid="settings-overview">{{
        t("overviewSettings.menu")
      }}</RouterLink>
    </section>
  </section>
</template>
