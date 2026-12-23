import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";

// Read from disk: the test runner does not hand stylesheets to tests (runs from web/).
const css = readFileSync(resolve(process.cwd(), "src/style.css"), "utf8");

// The theme tokens meet WCAG AA in both themes: 4.5:1 for text, 3:1 for control boundaries,
// focus rings and the active marker.

function block(selector: string): Record<string, string> {
  const start = css.indexOf(`\n${selector} {`);
  expect(start).toBeGreaterThanOrEqual(0);
  const body = css.slice(start, css.indexOf("\n}", start));
  return Object.fromEntries([...body.matchAll(/--fw-([a-z-]+):\s*(#[0-9a-f]{6});/g)].map((m) => [m[1]!, m[2]!]));
}

function luminance(hex: string): number {
  const [r, g, b] = [1, 3, 5].map((i) => {
    const c = parseInt(hex.slice(i, i + 2), 16) / 255;
    return c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * r! + 0.7152 * g! + 0.0722 * b!;
}

function contrast(a: string, b: string): number {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x);
  return (hi! + 0.05) / (lo! + 0.05);
}

const surfaces = ["background", "card", "muted"];
const TEXT: [string, string[]][] = [
  ["foreground", [...surfaces, "accent"]],
  ["foreground-soft", [...surfaces, "accent"]],
  ["muted-foreground", [...surfaces, "accent", "primary-soft"]],
  ["primary", [...surfaces, "primary-soft"]],
  ["primary-foreground", ["primary", "primary-hover"]],
  ["primary-ink", ["primary-soft"]],
  ["danger-foreground", ["danger", "danger-hover"]],
  ...(["success", "warning", "danger", "info"].flatMap((s) => [
    [s, [...surfaces, "accent"]],
    [`${s}-ink`, [`${s}-soft`]],
  ]) as [string, string[]][]),
  ["cell-foreground", ["cell"]],
  ["warning-ink", ["warning-soft"]],
  ["code-foreground", ["code"]],
  ["code-muted", ["code"]],
  ["code-danger", ["code"]],
  ["code-warning", ["code"]],
];
const NON_TEXT: [string, string[]][] = [
  ["input", [...surfaces, "accent"]],
  ["ring", [...surfaces, "accent", "primary-soft"]],
  ["primary", ["primary-soft", "card"]],
  ["cell", ["card", "background"]],
];

describe.each([":root", ".dark"])("theme tokens (%s)", (selector) => {
  const tokens = block(selector);

  it("defines every token in hex", () => {
    for (const [fg, bgs] of [...TEXT, ...NON_TEXT]) for (const t of [fg, ...bgs]) expect(tokens[t], t).toMatch(/^#/);
  });

  it("meets 4.5:1 for text", () => {
    const low = TEXT.flatMap(([fg, bgs]) =>
      bgs.filter((bg) => contrast(tokens[fg]!, tokens[bg]!) < 4.5).map((bg) => `${fg} on ${bg}`),
    );
    expect(low).toEqual([]);
  });

  it("meets 3:1 for control boundaries and focus rings", () => {
    const low = NON_TEXT.flatMap(([fg, bgs]) =>
      bgs.filter((bg) => contrast(tokens[fg]!, tokens[bg]!) < 3).map((bg) => `${fg} on ${bg}`),
    );
    expect(low).toEqual([]);
  });

  it("keeps the brand colour in the blue range", () => {
    const hex = tokens.primary!;
    const [r, g, b] = [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16) / 255) as [number, number, number];
    const max = Math.max(r, g, b);
    const d = max - Math.min(r, g, b);
    const hue = max === b ? 60 * ((r - g) / d + 4) : max === g ? 60 * ((b - r) / d + 2) : 60 * (((g - b) / d) % 6);
    expect(hue).toBeGreaterThanOrEqual(200);
    expect(hue).toBeLessThanOrEqual(225);
  });
});
