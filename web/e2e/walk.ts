// P18 (every screen complete in English and Italian): a walk of every route of the router in
// one language. On each screen: <html lang> is the language, and no text node or label
// attribute (placeholder, title, aria-label, alt) is shaped like a catalog key (a missing message
// renders its key: also a dynamic key such as `restore.failures.${code}` missing from every
// catalog) or, in a language other than English, an English catalog message whose translation
// differs (a hard-coded string, or a message missing from that catalog falling back to English).
// Console errors and 5xx answers are caught by the caller's watcher. Used by ui.spec.ts.
import { expect, type Page } from "@playwright/test";
import en from "../src/i18n/locales/en";
import it from "../src/i18n/locales/it";

type Catalog = { [key: string]: string | Catalog };

function flatten(catalog: Catalog, prefix = "", out = new Map<string, string>()): Map<string, string> {
  for (const [k, v] of Object.entries(catalog)) {
    const key = prefix ? `${prefix}.${k}` : k;
    if (typeof v === "string") out.set(key, v);
    else flatten(v, key, out);
  }
  return out;
}

const CATALOGS: Record<string, Map<string, string>> = {
  en: flatten(en as unknown as Catalog),
  it: flatten(it as unknown as Catalog),
};

/** A text shaped like a message key: a top-level namespace of the English catalog, then dotted
 * names ("restore.failures.data_failed"), whether or not the key exists. */
const KEY_SHAPE = new RegExp(`^(?:${Object.keys(en).join("|")})(?:\\.[A-Za-z0-9_-]+)+$`);

/** English messages that must not appear in `lang`: translated differently there, and not
 * equal to any message of `lang` (product names, units). Messages with placeholders are matched
 * as patterns when their fixed text is long enough to be telling. */
function englishOnly(lang: string): { exact: Set<string>; patterns: RegExp[] } {
  const source = CATALOGS.en!;
  const target = CATALOGS[lang]!;
  const targetValues = new Set(target.values());
  const exact = new Set<string>();
  const patterns: RegExp[] = [];
  for (const [key, value] of source) {
    // A language's name is shown in that language in every interface (the language picker).
    if (key === "language.self") continue;
    const text = value.replace(/\s+/g, " ").trim();
    if (target.get(key) === value || targetValues.has(value) || text.length < 3) continue;
    if (!/[A-Za-z]/.test(text)) continue;
    if (!text.includes("{")) {
      exact.add(text);
      continue;
    }
    const fixed = text.replace(/\{[^}]*\}/g, "");
    if (fixed.replace(/[^A-Za-z]/g, "").length < 12) continue;
    const parts = text.split(/\{[^}]*\}/).map((p) => p.replace(/[.*+?^$()|[\]\\]/g, "\\$&"));
    patterns.push(new RegExp(`^${parts.join(".+?")}$`));
  }
  return { exact, patterns };
}

/** Visible-or-not text of the page: text nodes and label attributes, outside code, the lines of
 * an operation's log (a technical record in English by design; the log's own labels are
 * checked) and the audit table (actions are codes). */
async function texts(page: Page): Promise<string[]> {
  return page.evaluate(() => {
    const skip = "script, style, pre, code, kbd, [data-testid='audit-table'], [data-testid='operation-log'] [data-level]";
    const out: string[] = [];
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    for (let n = walker.nextNode(); n; n = walker.nextNode()) {
      const parent = n.parentElement;
      if (!parent || parent.closest(skip)) continue;
      const t = (n.textContent ?? "").replace(/\s+/g, " ").trim();
      if (t) out.push(t);
    }
    for (const el of document.querySelectorAll("[placeholder], [title], [aria-label], [alt]")) {
      if (el.closest(skip)) continue;
      for (const name of ["placeholder", "title", "aria-label", "alt"]) {
        const v = el.getAttribute(name)?.replace(/\s+/g, " ").trim();
        if (v) out.push(v);
      }
    }
    return out;
  });
}

/** Problems of one screen in `lang` (empty when complete). */
export async function screenProblems(page: Page, lang: string): Promise<string[]> {
  const problems: string[] = [];
  const htmlLang = await page.evaluate(() => document.documentElement.lang);
  if (htmlLang !== lang) problems.push(`<html lang="${htmlLang}">`);
  const english = lang === "en" ? null : englishOnly(lang);
  for (const t of await texts(page)) {
    if (KEY_SHAPE.test(t)) problems.push(`catalog key shown: "${t}"`);
    if (english && (english.exact.has(t) || english.patterns.some((p) => p.test(t)))) {
      problems.push(`English text: "${t}"`);
    }
  }
  return [...new Set(problems)];
}

/** Open each path, wait for its heading and its data, and collect the problems. */
export async function walk(page: Page, lang: string, paths: string[]): Promise<string[]> {
  const problems: string[] = [];
  for (const path of paths) {
    await page.goto(path);
    await expect(page.locator("h1").first()).toBeVisible();
    await page.waitForLoadState("networkidle");
    for (const p of await screenProblems(page, lang)) problems.push(`${lang} ${path}: ${p}`);
  }
  return problems;
}

/** A screen before sign-in (setup wizard, restore form, sign-in) in Italian then English, through
 * the page's own language switcher (nothing is reloaded: the wizard keeps its state). The page is
 * left in English; returns the problems of both languages. */
export async function bareProblems(page: Page, where: string): Promise<string[]> {
  const select = page.locator("header select");
  const problems: string[] = [];
  for (const lang of ["it", "en"]) {
    await select.selectOption(lang);
    await expect(page.locator("html")).toHaveAttribute("lang", lang);
    for (const p of await screenProblems(page, lang)) problems.push(`${lang} ${where}: ${p}`);
  }
  return problems;
}
