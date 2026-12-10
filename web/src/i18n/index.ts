import { computed } from "vue";
import { createI18n, useI18n } from "vue-i18n";
import { readPref, writePref } from "@/lib/storage";
import en, { type MessageSchema } from "./locales/en";

/** A language code: the name of a catalog file in ./locales (en.ts, it.ts...). */
export type Locale = string;

// Every catalog file in ./locales is a language: adding one needs no code change.
const catalogs = import.meta.glob<MessageSchema>("./locales/*.ts", { eager: true, import: "default" });

export const messages: { en: MessageSchema } & Record<Locale, MessageSchema> = {
  ...Object.fromEntries(
    Object.entries(catalogs).map(([path, catalog]) => [path.replace(/^.*\/([^/]+)\.ts$/, "$1"), catalog]),
  ),
  en,
};

/** Language codes, English first (the fallback), then alphabetical. */
export const SUPPORTED_LOCALES: readonly Locale[] = ["en", ...Object.keys(messages).filter((l) => l !== "en").sort()];

/** Name of a language in that language (from its own catalog). */
export function languageName(locale: Locale): string {
  return messages[locale]?.language.self ?? locale;
}

const KEY = "ferryway.locale";

export function isLocale(value: unknown): value is Locale {
  return typeof value === "string" && SUPPORTED_LOCALES.includes(value);
}

/** Language before sign-in: last choice in this browser, else the browser language, else English. */
export function detectLocale(): Locale {
  const stored = readPref(KEY);
  if (isLocale(stored)) return stored;
  const lang = (typeof navigator !== "undefined" ? navigator.language : "").slice(0, 2).toLowerCase();
  return isLocale(lang) ? lang : "en";
}

export function createAppI18n(locale: Locale = "en") {
  return createI18n<[MessageSchema], Locale, false>({
    legacy: false,
    locale,
    fallbackLocale: "en",
    messages,
  });
}

/** Current interface language and a setter that also updates <html lang>. */
export function useLocale() {
  const { locale } = useI18n({ useScope: "global" });
  return {
    locale: computed<Locale>(() => (isLocale(locale.value) ? locale.value : "en")),
    setLocale(next: Locale) {
      locale.value = next;
      document.documentElement.lang = next;
      writePref(KEY, next);
    },
  };
}
