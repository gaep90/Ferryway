import { createI18n } from "vue-i18n";
import en, { type MessageSchema } from "./locales/en";
import it from "./locales/it";

export const SUPPORTED_LOCALES = ["en", "it"] as const;
export type Locale = (typeof SUPPORTED_LOCALES)[number];

export const messages: Record<Locale, MessageSchema> = { en, it };

export function createAppI18n(locale: Locale = "en") {
  return createI18n<[MessageSchema], Locale, false>({
    legacy: false,
    locale,
    fallbackLocale: "en",
    messages,
  });
}
