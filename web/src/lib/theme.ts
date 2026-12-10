import { ref } from "vue";
import { readPref, writePref } from "./storage";

export type ThemePref = "system" | "light" | "dark";
export const THEME_PREFS: readonly ThemePref[] = ["system", "light", "dark"];
const KEY = "ferryway.theme";

function stored(): ThemePref {
  const value = readPref(KEY);
  return value === "light" || value === "dark" ? value : "system";
}

/** The user's choice for this browser. */
export const themePref = ref<ThemePref>("system");
/** The theme actually shown. */
export const effectiveTheme = ref<"light" | "dark">("light");

function systemDark(): boolean {
  return typeof window.matchMedia === "function" && window.matchMedia("(prefers-color-scheme: dark)").matches;
}

function apply(): void {
  const dark = themePref.value === "dark" || (themePref.value === "system" && systemDark());
  effectiveTheme.value = dark ? "dark" : "light";
  document.documentElement.classList.toggle("dark", dark);
  document.documentElement.style.colorScheme = dark ? "dark" : "light";
}

export function setTheme(pref: ThemePref): void {
  themePref.value = pref;
  writePref(KEY, pref);
  apply();
}

export function initTheme(): void {
  themePref.value = stored();
  apply();
  if (typeof window.matchMedia === "function") {
    window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", apply);
  }
}
