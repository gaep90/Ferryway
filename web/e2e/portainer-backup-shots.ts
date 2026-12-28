// Screenshots and checks of the backup of Portainer's configuration (Settings → Portainer): the
// block, its settings and the guided restore, light and dark, on a desktop and at 320 px, in
// English and Italian. No central: dist/ is served locally and the API is mocked. Each screen is
// also checked: no console error, no request without a mock, no missing or English text
// (walk.ts), nothing wider than the window or its dialog; and the keyboard and focus through the
// dialog that opens over the steps. Usage, as for migration-shots.ts:
//
//   FW_SHOTS_DIR=<output directory> npx playwright test --config e2e/portainer-backup-shots.config.ts
import { mkdirSync, readFileSync } from "node:fs";
import { createServer, type Server } from "node:http";
import type { AddressInfo } from "node:net";
import { extname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { expect, test, type Page } from "@playwright/test";
import type { PortainerBackupCopy, PortainerBackups } from "../src/api/types";
import { uid } from "./migration-mock";
import { screenProblems } from "./walk";

const OUT = process.env.FW_SHOTS_DIR ?? "";
const DIST = fileURLToPath(new URL("../dist/", import.meta.url));
const NOW = Date.parse("2026-12-22T09:12:00Z");
const PASSWORD = "fake-Example_Password-0000000000000000000000";
const TYPES: Record<string, string> = {
  ".html": "text/html",
  ".js": "text/javascript",
  ".css": "text/css",
  ".svg": "image/svg+xml",
  ".woff2": "font/woff2",
  ".png": "image/png",
};

let server: Server;
let base = "";
test.beforeAll(async () => {
  if (!OUT) throw new Error("FW_SHOTS_DIR is not set (where the screenshots go)");
  mkdirSync(OUT, { recursive: true });
  server = createServer((req, res) => {
    const path = new URL(req.url ?? "/", "http://x").pathname;
    const ext = extname(path);
    try {
      const body = readFileSync(join(DIST, ext ? path : "index.html"));
      res.writeHead(200, { "Content-Type": TYPES[ext || ".html"] ?? "application/octet-stream" }).end(body);
    } catch {
      res.writeHead(404).end();
    }
  });
  await new Promise<void>((r) => server.listen(0, "127.0.0.1", r));
  base = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
});
test.afterAll(() => {
  server?.close();
});

const at = (hours: number) => new Date(NOW - hours * 3_600_000).toISOString();
const MAIN = uid(801);
const SECOND = uid(802);
const NAS = { destination_id: uid(701), name: "nas-example" };
const CLOUD = { destination_id: uid(702), name: "cloud-example" };
const copy = (n: number, hours: number, patch: Partial<PortainerBackupCopy> = {}): PortainerBackupCopy => ({
  run_id: uid(710 + n),
  created_at: at(hours),
  portainer_version: "2.45.5",
  size_bytes: 19_400 + n * 310,
  sha256: "3f9a1c5e7b2d4860".repeat(4),
  destinations: [NAS, CLOUD],
  moved_since: [],
  ...patch,
});
const settings = { enabled: true, at: "13:30", weekdays: [0, 1, 2, 3, 4, 5, 6], keep: { keep_last: 0, daily: 7, weekly: 4, monthly: 6, yearly: 0 } };
const BACKUPS: Record<string, PortainerBackups> = {
  [MAIN]: {
    settings,
    next_run_at: "2026-12-22T12:30:00Z",
    running: false,
    targets: [
      { ...NAS, last_success_at: at(20), failure_code: null },
      { ...CLOUD, last_success_at: at(68), failure_code: "destination_unreachable" },
    ],
    copies: [
      copy(1, 20, { destinations: [NAS] }),
      copy(2, 44, { destinations: [NAS], status: "unchecked" }),
      copy(3, 68),
      copy(4, 24 * 9, { portainer_version: "2.39.9", moved_since: ["notes", "a-stack-with-a-rather-long-name-example"] }),
    ],
  },
  [SECOND]: { settings: { ...settings, enabled: false }, next_run_at: null, running: true, targets: [{ ...NAS, last_success_at: null, failure_code: null }, { ...CLOUD, last_success_at: at(68), failure_code: "repository_missing" }], copies: [] },
};
const instance = (id: string, name: string) => ({
  id,
  name,
  url: `https://${name}.example.test:9443`,
  allow_http: false,
  tls_mode: "system",
  has_ca_pem: false,
  version: "2.45.5",
  version_supported: true,
  last_ok_at: at(0.1),
  last_error: null,
});

function answer(lang: string, path: string): unknown {
  const backups = /^\/portainer-instances\/([0-9a-f-]{36})\/backups$/.exec(path);
  if (backups) return BACKUPS[backups[1]!];
  const fixed: Record<string, unknown> = {
    "/setup/status": { mode: "ready" },
    "/auth/me": { id: uid(901), username: "alex", role: "admin", language: lang, disabled: false, created_at: at(9000), mfa_enrolled: true },
    "/recovery/hold": { held: false, since: null, catalog_created_at: null },
    "/alerts/summary": { unread: 0, open: 0, open_by_severity: {} },
    "/portainer-instances": [instance(MAIN, "portainer-main"), instance(SECOND, "portainer-second")],
    "/portainer-backups/removed": [{ instance_id: uid(703), instance_name: "portainer-of-the-old-server", copies: [copy(5, 24 * 20), copy(6, 24 * 21)] }],
    "/schedules/settings": { max_parallel_nodes: 1, queue_wait_minutes: 60, installation_time_zone: "Europe/Rome" },
  };
  return fixed[path];
}

/** The other cards of the Settings page are not under test: their routes answer "not ready". */
const OTHERS = /^\/(maintenance|recovery)\b/;

async function wider(page: Page): Promise<string[]> {
  return page.evaluate(() => {
    const out: string[] = [];
    const root = document.documentElement;
    if (root.scrollWidth > root.clientWidth) out.push(`the page is ${root.scrollWidth - root.clientWidth} px wider than the window`);
    for (const d of document.querySelectorAll('[role="dialog"]')) if (d.scrollWidth > d.clientWidth) out.push(`a dialog scrolls sideways by ${d.scrollWidth - d.clientWidth} px`);
    return out;
  });
}

const VARIANTS = [
  { name: "desktop-light", lang: "en", theme: "light", width: 1280, height: 900 },
  { name: "desktop-dark", lang: "it", theme: "dark", width: 1280, height: 900 },
  { name: "phone320-light", lang: "it", theme: "light", width: 320, height: 720 },
  { name: "phone320-dark", lang: "en", theme: "dark", width: 320, height: 720 },
] as const;

for (const v of VARIANTS) {
  test(v.name, async ({ browser }) => {
    const context = await browser.newContext({
      viewport: { width: v.width, height: v.height },
      locale: v.lang === "it" ? "it-IT" : "en-GB",
      colorScheme: v.theme,
      acceptDownloads: true,
    });
    const page = await context.newPage();
    const problems: string[] = [];
    const codes: string[] = [];
    page.on("pageerror", (err) => problems.push(`page error: ${err.message}`));
    page.on("console", (msg) => {
      if (msg.type() === "error" && !msg.text().includes("503")) problems.push(`console: ${msg.text()}`);
    });
    await page.clock.setFixedTime(new Date(NOW));
    await page.route("**/api/v1/**", async (route) => {
      const request = route.request();
      const path = new URL(request.url()).pathname.replace("/api/v1", "");
      if (request.method() === "POST" && /\/(download|password)$/.test(path)) {
        codes.push(`${path.split("/").pop()} ${request.headers()["x-ferryway-totp"]}`);
        if (path.endsWith("/password")) return route.fulfill({ json: { password: PASSWORD } });
        return route.fulfill({ body: Buffer.from("fake archive"), contentType: "application/octet-stream" });
      }
      const body = request.method() === "GET" ? answer(v.lang, path) : undefined;
      if (body !== undefined) return route.fulfill({ json: body });
      if (OTHERS.test(path)) return route.fulfill({ status: 503, json: { detail: "x", code: "not_ready" } });
      problems.push(`not mocked: ${request.method()} ${path}`);
      return route.fulfill({ status: 404, json: { detail: "not mocked" } });
    });
    let n = 0;
    const check = async (where: string) => {
      problems.push(...[...(await screenProblems(page, v.lang)), ...(await wider(page))].map((p) => `${where}: ${p}`));
    };
    const shot = async (where: string, target: "page" | "block" = "page") => {
      await check(where);
      const path = join(OUT, `${v.name}-${String(++n).padStart(2, "0")}-${where}.png`);
      if (target === "block") {
        // A window taller than the block: the page's sticky header stays off it.
        await page.setViewportSize({ width: v.width, height: 4000 });
        await page.getByTestId("portainer-settings").screenshot({ path, animations: "disabled" });
        await page.setViewportSize({ width: v.width, height: v.height });
      } else await page.screenshot({ path, animations: "disabled" });
    };
    const scrollDialog = (y: number) => page.getByRole("dialog").first().evaluate((d, top) => d.scrollTo(0, top), y);
    const block = page.getByTestId("backup-portainer-main");
    const guide = page.getByTestId("restore-guide");

    await page.goto(`${base}/settings`);
    await expect(block.getByTestId("backup-next")).toBeVisible();
    await page.evaluate(() => document.fonts.ready);
    await shot("block", "block");
    await block.getByTestId("backup-copies-toggle").focus();
    await page.keyboard.press("Enter");
    await expect(block.getByTestId("backup-copies")).toBeVisible();
    await page.getByTestId("removed-toggle-portainer-of-the-old-server").click();
    await expect(page.getByTestId(`copy-${uid(716)}`)).toBeVisible();
    await shot("copies", "block");

    await block.getByTestId("backup-settings").click();
    await expect(page.getByTestId("backup-form")).toBeVisible();
    await shot("settings");
    await page.keyboard.press("Escape");
    await expect(block.getByTestId("backup-settings")).toBeFocused();

    // The copy older than a move: confirm, then the file and the password with one code each.
    const restore = block.getByTestId(`restore-${uid(714)}`);
    await restore.focus();
    await page.keyboard.press("Enter");
    await expect(guide).toBeVisible();
    await shot("guide-top");
    await page.getByTestId("guide-download").click();
    await expect(page.getByTestId("guide-moved-error")).toBeVisible();
    await shot("guide-confirm-first");
    await page.getByTestId("guide-moved-confirm").check();

    await page.getByTestId("guide-download").click();
    await expect(page.getByTestId("totp-input")).toBeFocused();
    await shot("guide-code");
    // Escape closes the code only; the steps stay and the focus is back on the button.
    await page.keyboard.press("Escape");
    await expect(page.getByTestId("totp-input")).toBeHidden();
    await expect(guide).toBeVisible();
    await expect(page.getByTestId("guide-download")).toBeFocused();
    await page.keyboard.press("Enter");
    await page.getByTestId("totp-input").fill("123456");
    const download = page.waitForEvent("download");
    await page.keyboard.press("Enter");
    expect((await download).suggestedFilename()).toBe("portainer-main-2026-12-13-1012.tar.gz.encrypted"); // the time the page shows
    // Only the long file name may break inside a word.
    await expect(page.getByTestId("guide-downloaded")).toHaveCSS("word-break", "normal");

    await page.getByTestId("guide-password").click();
    await page.getByTestId("totp-input").fill("654321");
    await page.getByTestId("stepup-submit").click();
    await expect(page.getByTestId("guide-password-value")).toHaveText(PASSWORD);
    await expect(page.getByTestId("guide-password")).toBeFocused();
    expect(codes).toEqual(["download 123456", "password 654321"]);
    await page.getByTestId("guide-password-value").scrollIntoViewIfNeeded();
    await shot("guide-password");
    await scrollDialog(100_000);
    await shot("guide-end");
    await page.getByTestId("guide-close").click();
    await expect(guide).toBeHidden();
    await expect(restore).toBeFocused();
    expect(await page.content()).not.toContain(PASSWORD);
    await context.close();
    expect(problems).toEqual([]);
  });
}
