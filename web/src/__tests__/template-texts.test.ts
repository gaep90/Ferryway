// P18: no text written straight into a template. Every word a page shows comes from the
// catalogs; the few literals allowed are example addresses and formats, the same in every
// language, listed below.
import { describe, expect, it } from "vitest";

const files = import.meta.glob<string>("../**/*.vue", { query: "?raw", import: "default", eager: true });
const EXAMPLES = new Set([
  "https://api.telegram.org",
  "https://ferryway.example.test",
  "/mnt/backup",
  "central.example.test",
  "XXXX-XXXX-…",
]);
const TAG = /<(?:[^<>"']|"[^"]*"|'[^']*')*>/g;
const WORD = /\p{L}{2}/u;

function literals(source: string): string[] {
  const start = source.indexOf("<template>");
  const end = source.lastIndexOf("</template>");
  if (start < 0) return [];
  const template = source.slice(start, end).replace(/<!--[\s\S]*?-->/g, "").replace(/\{\{[\s\S]*?\}\}/g, "");
  const attributes = [...template.matchAll(/\s(?:title|placeholder|aria-label|alt|label)="([^"]*)"/g)].map((m) => m[1]!);
  return [...template.replace(TAG, "\n").split("\n"), ...attributes].map((x) => x.trim()).filter((x) => WORD.test(x));
}

describe("[P18] templates", () => {
  it("finds a text and an attribute written by hand", () => {
    expect(literals('<template><p :class="a > b">Hello</p><input placeholder="Your name" /><b>{{ t("x") }}</b></template>')).toEqual([
      "Hello",
      "Your name",
    ]);
  });

  it("hold no text of their own", () => {
    expect(Object.keys(files).length).toBeGreaterThan(50);
    const found = Object.entries(files).flatMap(([file, source]) =>
      literals(source).filter((x) => !EXAMPLES.has(x)).map((x) => `${file}: ${x}`),
    );
    expect(found).toEqual([]);
  });
});
