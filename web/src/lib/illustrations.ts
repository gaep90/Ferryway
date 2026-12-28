// Illustrations of the brand kit (branding/app and branding/extra/app), one file per theme.
// Imported as URLs: the SVGs are separate files in the build, never inlined in the JavaScript
// (vite.config.ts turns inlining off for SVG).
const files = import.meta.glob<string>("../assets/illustrations/*.svg", { eager: true, query: "?url", import: "default" });

export const ILLUSTRATIONS = [
  "setup-welcome",
  "setup-master-key",
  "setup-complete",
  "login",
  "no-nodes",
  "no-stacks",
  "no-backups",
  "no-schedules",
  "no-destinations",
  "no-alerts",
  "no-results",
  "not-found",
  "server-error",
  "access-denied",
  "restore",
  "migration",
] as const;
export type IllustrationName = (typeof ILLUSTRATIONS)[number];

/** Drawing size of the source files: every illustration is 800 × 480, the sign-in panel is taller. */
export function illustrationSize(name: IllustrationName): { width: number; height: number } {
  return name === "login" ? { width: 800, height: 1040 } : { width: 800, height: 480 };
}

/** URL of the file for `theme`: `-light` files are drawn for light backgrounds, `-dark` for dark ones. */
export function illustrationUrl(name: IllustrationName, theme: "light" | "dark"): string {
  const url = files[`../assets/illustrations/${name}-${theme}.svg`];
  if (!url) throw new Error(`illustration not found: ${name}-${theme}`);
  return url;
}
