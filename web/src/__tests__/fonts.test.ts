import { existsSync, readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";

// The typefaces are bundled (no request leaves the server): Inter for text and tables, Space
// Grotesk for headings, latin and latin-ext only, shown with the system font until loaded.
const web = process.cwd();
const style = readFileSync(resolve(web, "src/style.css"), "utf8");
const fonts = readFileSync(resolve(web, "src/fonts.css"), "utf8");

describe("fonts", () => {
  it("are the theme's text and heading tokens, with system fallbacks", () => {
    expect(style).toMatch(/--font-sans: "Inter Variable", ui-sans-serif/);
    expect(style).toMatch(/--font-heading: "Space Grotesk Variable", /);
    expect(style).toContain('@import "./fonts.css";');
    // Headings use the heading font; tables line up their figures.
    expect(style).toMatch(/h3 \{\s*font-family: var\(--font-heading\);/);
    expect(style).toMatch(/table \{\s*font-variant-numeric: tabular-nums;/);
  });

  it("come from the pinned packages, latin and latin-ext only, swapped in when loaded", () => {
    const files = [...fonts.matchAll(/url\("([^"]+)"\)/g)].map((m) => m[1]!);
    expect(files).toEqual([
      "@fontsource-variable/inter/files/inter-latin-ext-wght-normal.woff2",
      "@fontsource-variable/inter/files/inter-latin-wght-normal.woff2",
      "@fontsource-variable/space-grotesk/files/space-grotesk-latin-ext-wght-normal.woff2",
      "@fontsource-variable/space-grotesk/files/space-grotesk-latin-wght-normal.woff2",
    ]);
    for (const f of files) expect(existsSync(resolve(web, "node_modules", f)), f).toBe(true);
    expect(fonts.match(/font-display: swap;/g)).toHaveLength(4);
    expect(fonts).not.toMatch(/https?:/);

    const pkg = JSON.parse(readFileSync(resolve(web, "package.json"), "utf8")) as { dependencies: Record<string, string> };
    expect(pkg.dependencies["@fontsource-variable/inter"]).toMatch(/^\d+\.\d+\.\d+$/);
    expect(pkg.dependencies["@fontsource-variable/space-grotesk"]).toMatch(/^\d+\.\d+\.\d+$/);
  });
});
