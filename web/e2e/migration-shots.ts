// Screenshots and checks of every migration screen, from the stack page to the final
// confirmation and to "back to the old node", on a desktop and a phone, in English and Italian.
// No central: dist/ is served locally and the API is mocked with migration-mock.ts. Each screen is
// also checked: no console error, no request without a mock, no missing or English text
// (walk.ts), nothing wider than the window. Usage (more in tests/e2e/README.md):
//
//   FW_SHOTS_DIR=<output directory> npx playwright test --config e2e/migration-shots.config.ts
import { mkdirSync, readFileSync } from "node:fs";
import { createServer, type Server } from "node:http";
import type { AddressInfo } from "node:net";
import { extname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { expect, test, type Browser, type Page } from "@playwright/test";
import type { MigrationDetail } from "../src/lib/migrations";
import { example, EXAMPLE_BY_ID, exampleId, EXAMPLES, FROM, STACK, summary, TO, uid, type Example } from "./migration-mock";
import { screenProblems } from "./walk";

const OUT = process.env.FW_SHOTS_DIR ?? "";
const DIST = fileURLToPath(new URL("../dist/", import.meta.url));
const NOW = Date.parse("2026-12-22T09:12:00Z");
const LANGS = ["en", "it"] as const;
type Lang = (typeof LANGS)[number];
const SIZES = { desktop: { width: 1280, height: 860 }, phone: { width: 390, height: 780 } } as const;
type Size = keyof typeof SIZES;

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

const at = (ms: number) => new Date(NOW - ms).toISOString();
const component = (id: string, kind: string, key: string, summary_: object, extra: object = {}) => ({ id, kind, key, present: true, summary: summary_, ...extra });
const included = { included: true, included_override: null, choosable: true };
const COUNTS = { to_verify: 0, not_checked_14d: 0, prune_failed: 0, unknown_copies: 0 };

function stackDetail(migration: MigrationDetail | null) {
  const node = migration && ["pending_confirmation", "cleaning", "closed"].includes(migration.state) ? TO : FROM;
  return {
    id: STACK.id,
    node_id: node.id,
    node_name: node.name,
    key: `compose:${STACK.name}`,
    kind: "compose",
    name: STACK.name,
    status: "present",
    first_seen_at: at(20 * 86_400_000),
    last_seen_at: at(60_000),
    portainer_instance_id: uid(801),
    portainer_stack_id: 3,
    definition_source: "portainer",
    definition_drift: "not_applicable",
    definition_flags: {},
    definition_read_at: at(3_600_000),
    has_database: true,
    has_database_detected: true,
    has_database_override: null,
    containers_running: 3,
    containers_total: 3,
    health: "healthy",
    max_downtime_minutes: 30,
    health_timeout_minutes: 5,
    components: [
      component("c1", "container", "notes-app-1", { image_ref: "registry.example.test/notes:4.2", state: "running", health: "healthy", restart_policy: "unless-stopped", compose: { service: "app", oneoff: false } }),
      component("c2", "container", "notes-db-1", { image_ref: "postgres:18", state: "running", health: "healthy", restart_policy: "unless-stopped", compose: { service: "db", oneoff: false } }),
      component("v1", "volume", "notes_data", { driver: "local", kind: "local", destinations: ["/var/lib/notes"] }, included),
      component("v2", "volume", "notes_db", { driver: "local", kind: "local", destinations: ["/var/lib/postgresql"] }, included),
    ],
    migration: migration && !["closed", "returned", "cancelled", "failed"].includes(migration.state) ? { id: migration.id, state: migration.state } : null,
  };
}

const target = (id: string, name: string, patch: object = {}) => ({
  node_id: id,
  name,
  connected: true,
  portainer: { instance_id: uid(801), environment_name: name },
  architecture: "amd64",
  agent_version: "0.2.0",
  eligible: true,
  reason: null,
  ...patch,
});

/** What the mocked central knows: the migration shown, changed by the requests of a journey. */
interface World {
  lang: Lang;
  migration: MigrationDetail | null;
  /** Other migrations of the list and the Overview card. */
  others: MigrationDetail[];
  requests: { method: string; path: string; body: unknown }[];
}

function answer(world: World, method: string, path: string): unknown {
  const m = world.migration;
  const all = [...(m ? [m] : []), ...world.others];
  const open = all.filter((x) => !["closed", "returned", "cancelled", "failed"].includes(x.state));
  const overviewItem = (x: MigrationDetail) => ({ ...summary(x), since: x.switched_at ?? x.updated_at, percent: x.state === "precopying" ? 64 : null });
  const byId = /^\/migrations\/([0-9a-f-]{36})$/.exec(path);
  if (method === "GET" && byId) {
    const found = all.find((x) => x.id === byId[1]);
    if (found) return found;
    const name = EXAMPLE_BY_ID.get(byId[1]!);
    return name ? example(name, NOW) : undefined;
  }
  const fixed: Record<string, unknown> = {
    "GET /setup/status": { mode: "ready" },
    "GET /auth/me": { id: uid(901), username: "alex", role: "admin", language: world.lang, disabled: false, created_at: at(1e9), mfa_enrolled: true },
    "GET /recovery/hold": { held: false, since: null, catalog_created_at: null },
    "GET /alerts/summary": { unread: 0, open: 0, open_by_severity: {} },
    [`GET /stacks/${STACK.id}`]: stackDetail(m),
    [`GET /stacks/${STACK.id}/claims`]: { claims: [], history: [] },
    [`GET /stacks/${STACK.id}/schedules`]: [],
    "GET /restores": [],
    "GET /stacks": [
      stackDetail(m),
      { ...stackDetail(null), id: uid(104), name: "wiki", node_id: TO.id, node_name: TO.name, key: "compose:wiki" },
      { ...stackDetail(null), id: uid(105), name: "status-page", status: "missing", key: "compose:status-page" },
    ],
    "GET /migrations/targets": {
      migratable: { ok: true, reason: null },
      targets: [
        target(TO.id, TO.name),
        target(uid(3), "node-example-3", { architecture: "arm64", eligible: false, reason: "architecture" }),
        target(uid(4), "node-example-4", { connected: false, eligible: false, reason: "not_connected" }),
      ],
    },
    "GET /migrations": { items: all.map(summary), next_cursor: null },
    "GET /overview": {
      generated_at: at(0),
      last_round: null,
      stacks_total: 3,
      stacks_without_recent_copy: [],
      stacks_unscheduled: [],
      nodes_total: 4,
      nodes_unreachable: [],
      destinations: [],
      alerts: { open: 0, open_by_severity: {} },
      maintenance: COUNTS,
      migrations: {
        pending: open.filter((x) => x.state === "pending_confirmation").map(overviewItem),
        running: open.filter((x) => !["pending_confirmation", "rolled_back", "rollback_failed"].includes(x.state)).map(overviewItem),
        attention: open.filter((x) => ["rolled_back", "rollback_failed"].includes(x.state)).map(overviewItem),
      },
    },
  };
  return fixed[`${method} ${path}`];
}

/** A page of the app in one language and size, answering from `world`. */
async function open(browser: Browser, size: Size, world: World, theme: "light" | "dark" = "light") {
  const context = await browser.newContext({ viewport: SIZES[size], locale: world.lang === "it" ? "it-IT" : "en-GB", colorScheme: theme, hasTouch: size === "phone" });
  const page = await context.newPage();
  const problems: string[] = [];
  page.on("pageerror", (err) => problems.push(`page error: ${err.message}`));
  page.on("console", (msg) => {
    if (msg.type() === "error") problems.push(`console: ${msg.text()}`);
  });
  await page.clock.setFixedTime(new Date(NOW));
  await page.route("**/api/v1/**", async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname.replace("/api/v1", "");
    const method = request.method();
    if (method !== "GET") {
      world.requests.push({ method, path, body: request.postDataJSON() as unknown });
      const act = ACTIONS[path.split("/").pop() ?? ""] ?? ACTIONS[`${method} ${path}`];
      if (act) return route.fulfill({ status: 200, json: act(world, request.postDataJSON()) });
    }
    const body = answer(world, method, path);
    if (body === undefined) {
      problems.push(`not mocked: ${method} ${path}`);
      return route.fulfill({ status: 404, json: { detail: "not mocked" } });
    }
    return route.fulfill({ json: body });
  });
  return { page, problems, close: () => context.close() };
}

const go = (world: World, name: Example) => {
  world.migration = { ...example(name, NOW), id: exampleId("checking") };
  return { ...world.migration, operation_id: world.migration.operation_id ?? uid(601) };
};
/** The requests of the journey: each moves the migration to its next example. */
const ACTIONS: Record<string, (world: World, body: unknown) => unknown> = {
  "POST /migrations": (world) => {
    go(world, "checking");
    return { migration_id: exampleId("checking") };
  },
  precopy: (world) => go(world, "precopying"),
  switch: (world) => go(world, "switching"),
  confirm: (world) => go(world, "cleaning"),
  return: (world) => go(world, "returning"),
};

/** Text problems of the screen, and anything that makes the page scroll sideways. */
async function check(page: Page, lang: Lang, where: string): Promise<string[]> {
  const out = (await screenProblems(page, lang)).map((p) => `${where}: ${p}`);
  const wide = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
  if (wide > 0) out.push(`${where}: the page is ${wide} px wider than the window`);
  return out;
}

async function settled(page: Page) {
  await expect(page.locator("h1").first()).toBeVisible();
  await page.waitForLoadState("networkidle");
  await page.evaluate(() => document.fonts.ready);
}
const shot = (page: Page, name: string, fullPage = true) => page.screenshot({ path: join(OUT, `${name}.png`), fullPage, animations: "disabled" });

for (const lang of LANGS) {
  for (const size of Object.keys(SIZES) as Size[]) {
    test(`every state, ${lang}, ${size}`, async ({ browser }) => {
      const world: World = { lang, migration: null, others: [], requests: [] };
      const { page, problems, close } = await open(browser, size, world);
      for (const [i, name] of EXAMPLES.entries()) {
        const t0 = Date.now();
        await page.goto(`${base}/migrations/${exampleId(name)}`);
        const t1 = Date.now();
        await expect(page.getByTestId("migration-view")).toBeVisible();
        console.log(`TIMING ${Date.now() - t1} ${name} goto ${t1 - t0}`);
        await settled(page);
        problems.push(...(await check(page, lang, name)));
        await shot(page, `${lang}-${size}-state-${String(i + 1).padStart(2, "0")}-${name}`);
      }
      // The way out of a lost node: what it costs is said in its dialog.
      await page.goto(`${base}/migrations/${exampleId("arrival_lost")}`);
      await page.getByTestId("migration-return-lost").click();
      await expect(page.getByTestId("dialog-return-lost-name")).toBeVisible();
      problems.push(...(await check(page, lang, "return-lost-dialog")));
      await shot(page, `${lang}-${size}-return-lost-dialog`, false);
      // One migration per stack, as the central allows.
      const other = (name: Example, stack: string): MigrationDetail => ({ ...example(name, NOW), stack_id: uid(110 + stack.length), stack_name: stack });
      world.others = [other("precopying", "photos"), other("waiting_long", "mail"), other("rollback_failed", "calendar"), other("closed", "forum"), other("returned", "website-example")];
      for (const [name, path] of [
        ["list", "/migrations"],
        ["overview", "/"],
      ] as const) {
        await page.goto(`${base}${path}`);
        await settled(page);
        problems.push(...(await check(page, lang, name)));
        await shot(page, `${lang}-${size}-${name}`);
      }
      await close();
      expect(problems).toEqual([]);
    });
  }
}

/** The whole way, as a user goes it, by keyboard and pointer: stack page, arrival node, checks,
 * pre-copy, switch, waiting, then the confirmation or the way back. The mocked central answers each
 * request with the next example; the poll of the page finds the states in between. */
for (const lang of LANGS) {
  for (const size of Object.keys(SIZES) as Size[]) {
    test(`the whole way, ${lang}, ${size}`, async ({ browser }) => {
      const world: World = { lang, migration: null, others: [], requests: [] };
      const { page, problems, close } = await open(browser, size, world);
      let n = 0;
      const step = async (name: string, fullPage = true) => {
        problems.push(...(await check(page, lang, name)));
        await shot(page, `${lang}-${size}-way-${String(++n).padStart(2, "0")}-${name}`, fullPage);
      };
      /** The central moved on by itself: the page finds it out at its next poll. */
      const becomes = async (name: Example, state: string) => {
        go(world, name);
        await page.reload();
        await expect(page.getByTestId("migration-view")).toHaveAttribute("data-state", state);
        await settled(page);
      };
      const typeName = async (dialog: string) => {
        await page.getByTestId(`${dialog}-name`).fill(STACK.name);
        await page.getByTestId(`${dialog}-submit`).click();
        await expect(page.getByTestId("stepup-summary")).toBeVisible();
      };
      const code = async () => {
        await page.getByTestId("totp-input").fill("123456");
        await page.getByTestId("stepup-submit").click();
        await expect(page.getByTestId("stepup-summary")).toBeHidden();
      };
      const focusedTitle = () => expect(page.getByTestId("migration-status-title")).toBeFocused();

      await page.goto(`${base}/stacks/${STACK.id}`);
      await settled(page);
      await step("stack-page", false);
      await page.getByTestId("stack-migrate").focus();
      await page.keyboard.press("Enter");
      await expect(page.getByTestId("migration-targets")).toBeVisible();
      await page.getByTestId(`target-${TO.name}`).check();
      await step("arrival-node");
      await page.getByTestId("migration-target-submit").click();
      await expect(page.getByTestId("migration-view")).toHaveAttribute("data-state", "checking");
      await focusedTitle();
      await step("checking");

      await becomes("checks_accepted", "ready");
      await step("checks-done");
      await page.getByTestId("migration-precopy").click();
      await expect(page.getByTestId("dialog-precopy")).toBeVisible();
      await step("precopy-dialog", false);
      await page.getByTestId("dialog-precopy-submit").click();
      await expect(page.getByTestId("migration-view")).toHaveAttribute("data-state", "precopying");
      await focusedTitle();
      await page.getByTestId("migration-cancel").click();
      await expect(page.getByTestId("dialog-cancel")).toBeVisible();
      await step("cancel-dialog", false);
      await page.keyboard.press("Escape");
      await expect(page.getByTestId("migration-cancel")).toBeFocused();

      await becomes("ready_to_switch", "precopied");
      await page.getByTestId("migration-switch-start").click();
      await expect(page.getByTestId("dialog-switch-name")).toBeVisible();
      await step("switch-dialog", false);
      await typeName("dialog-switch");
      await step("switch-code", false);
      await code();
      await expect(page.getByTestId("migration-view")).toHaveAttribute("data-state", "switching");
      await focusedTitle();
      expect(world.requests.at(-1)).toMatchObject({ body: { name: STACK.name } });

      await becomes("waiting", "pending_confirmation");
      await page.goto(`${base}/stacks/${STACK.id}`);
      await expect(page.getByTestId("migration-banner")).toBeVisible();
      await settled(page);
      await step("stack-page-waiting", false);
      await page.getByTestId("migration-banner-link").click();
      await expect(page.getByTestId("migration-view")).toBeVisible();

      // The way back, up to the code; then the confirmation to the end.
      await page.getByTestId("migration-return").click();
      await expect(page.getByTestId("dialog-return-name")).toBeVisible();
      await step("return-dialog", false);
      await typeName("dialog-return");
      await code();
      await expect(page.getByTestId("migration-view")).toHaveAttribute("data-state", "returning");
      await focusedTitle();
      await becomes("returned", "returned");
      await step("returned");

      await becomes("waiting", "pending_confirmation");
      await page.getByTestId("migration-confirm").click();
      await expect(page.getByTestId("dialog-confirm-name")).toBeVisible();
      await step("confirm-dialog", false);
      await typeName("dialog-confirm");
      await code();
      await expect(page.getByTestId("migration-view")).toHaveAttribute("data-state", "cleaning");
      await becomes("closed", "closed");
      await step("closed");
      await close();
      expect(problems).toEqual([]);
    });
  }
}
