// Stages 2-4 through the browser against the real central (./dev e2e-ui): setup wizard,
// sign-in with password + TOTP, users and audit pages, adding a node with the command the UI
// shows (run as a real agent container in the node engine), the node connected; stage 4: the
// Stacks page with the fixtures tests/e2e/run.py deployed on that node (a Compose project and a
// standalone container), include/exclude choices that persist, the definition shown in clear
// only after the step-up code, the Portainer instance form; stage 8: a schedule made in the editor;
// the Restore and Activity pages; then every route in English and in Italian (P18, walk.ts),
// with a local destination and a scheduled run behind the detail pages; the page of a migration in
// every state of migration-mock.ts, whose detail alone is answered by the browser (this central
// has one node, so no migration can start here).
//
// Values are invented; the password is generated per run. Environment (set by tests/e2e/run.py):
// FW_SETUP_CODE, FW_PROJECT, FW_AGENT_HOST, FW_AGENT_PORT, FW_APP_SECRET (planted in the
// fixture's .env), FW_PORTAINER_URL, FW_PORTAINER_KEY, FW_PORTAINER_VERSION.
import { execFileSync } from "node:child_process";
import { createHmac, randomBytes } from "node:crypto";
import { fileURLToPath } from "node:url";
import { expect, test, type Page } from "@playwright/test";
import { example, exampleId, EXAMPLES } from "./migration-mock";
import { bareProblems, walk } from "./walk";

const ADMIN = "admin-example";
const PASSWORD = `e2e-${randomBytes(18).toString("base64url")}`;
const NODE = "node-example-ui";
const APP = "fw-e2e-app";
const SINGLE = "fw-e2e-single";
const INSTANCE = "portainer-example";
const SCHEDULE = "fw-e2e-ui-schedule";
const AGENT_HOST = process.env.FW_AGENT_HOST ?? "agent.example.test";
const AGENT_PORT = process.env.FW_AGENT_PORT ?? "8443";
const RUN_AGENT = fileURLToPath(new URL("../../tests/e2e/fwe2e.py", import.meta.url));

function env(name: string): string {
  const value = process.env[name];
  if (!value) throw new Error(`${name} is not set (run through ./dev e2e-ui)`);
  return value;
}

// RFC 6238 (SHA-1, 6 digits, 30 s). The central accepts one step before and after the current
// one, never a step at or below the last one used: each call returns a code for a fresh step and
// waits only when those steps are spent (same rule as tests/e2e/fwe2e.py).
class Totp {
  private lastStep = -1;
  constructor(private readonly secret: string) {}

  private code(step: number): string {
    const key = base32(this.secret);
    const counter = Buffer.alloc(8);
    counter.writeBigUInt64BE(BigInt(step));
    const digest = createHmac("sha1", key).update(counter).digest();
    const offset = digest[digest.length - 1]! & 0x0f;
    const n = digest.readUInt32BE(offset) & 0x7fffffff;
    return String(n % 1_000_000).padStart(6, "0");
  }

  async next(): Promise<string> {
    for (;;) {
      const now = Date.now() / 1000;
      const current = Math.floor(now / 30);
      const low = now - current * 30 < 20 ? current - 1 : current;
      const step = Math.max(this.lastStep + 1, low);
      if (step <= current + 1) {
        this.lastStep = step;
        return this.code(step);
      }
      await new Promise((r) => setTimeout(r, ((step - 1) * 30 - now + 1) * 1000));
    }
  }
}

function base32(text: string): Buffer {
  const alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567";
  let bits = "";
  for (const ch of text.replace(/[\s=]/g, "").toUpperCase()) {
    const v = alphabet.indexOf(ch);
    if (v < 0) throw new Error("invalid base32 secret");
    bits += v.toString(2).padStart(5, "0");
  }
  const bytes = [];
  for (let i = 0; i + 8 <= bits.length; i += 8) bytes.push(parseInt(bits.slice(i, i + 8), 2));
  return Buffer.from(bytes);
}

// Fail on browser errors and on server errors seen by the UI (contract mismatches show up here).
function watchErrors(page: Page): string[] {
  const problems: string[] = [];
  page.on("pageerror", (err) => problems.push(`page error: ${err.message}`));
  page.on("response", (resp) => {
    if (resp.url().includes("/api/") && resp.status() >= 500) problems.push(`${resp.status()} ${resp.url()}`);
  });
  // Expected noise: 4xx answers the UI handles, and the COOP header that browsers ignore on
  // plain HTTP (the test has no TLS-terminating proxy in front of the app).
  const expected = /status of 4\d\d|Cross-Origin-Opener-Policy header has been ignored/;
  page.on("console", (msg) => {
    if (msg.type() === "error" && !expected.test(msg.text())) problems.push(`console: ${msg.text()}`);
  });
  return problems;
}

/** Opens a page from the top bar: Overview directly, the others from their group's list. */
async function nav(page: Page, name: string) {
  const bar = page.getByTestId("top-nav");
  const link = bar.getByRole("link", { name, exact: true });
  if (!(await link.isVisible())) {
    for (const group of await bar.locator('[data-testid^="navgroup-"]').all()) {
      if ((await group.getAttribute("aria-expanded")) !== "true") await group.click();
      if (await link.isVisible()) break;
    }
  }
  await link.click();
}

// JSON API calls with the browser's session (the CSRF header on writes, as the UI sends it).
async function api(page: Page, method: string, path: string, body?: unknown, headers: Record<string, string> = {}) {
  const resp = await page.request.fetch(`/api/v1${path}`, {
    method,
    data: body,
    headers: method === "GET" ? headers : { "X-Requested-With": "ferryway", ...headers },
  });
  expect(resp.status(), `${method} ${path}`).toBeLessThan(300);
  const text = await resp.text();
  return text ? JSON.parse(text) : null;
}

// P17, browser collector: the rendered DOM (with the live values of the form fields, which the
// markup does not hold), localStorage, sessionStorage and every IndexedDB store.
async function browserStores(page: Page): Promise<string> {
  return page.evaluate(async () => {
    const parts: string[] = [document.documentElement.outerHTML];
    for (const el of Array.from(document.querySelectorAll("input, textarea, select"))) {
      parts.push((el as HTMLInputElement).value);
    }
    for (const store of [window.localStorage, window.sessionStorage]) {
      for (let i = 0; i < store.length; i++) {
        const key = store.key(i)!;
        parts.push(key, store.getItem(key) ?? "");
      }
    }
    const infos = typeof indexedDB.databases === "function" ? await indexedDB.databases() : [];
    for (const info of infos) {
      if (!info.name) continue;
      const db = await new Promise<IDBDatabase>((resolve, reject) => {
        const req = indexedDB.open(info.name!);
        req.onsuccess = () => resolve(req.result);
        req.onerror = () => reject(req.error);
      });
      for (const name of Array.from(db.objectStoreNames)) {
        const rows = await new Promise<unknown[]>((resolve, reject) => {
          const req = db.transaction(name, "readonly").objectStore(name).getAll();
          req.onsuccess = () => resolve(req.result);
          req.onerror = () => reject(req.error);
        });
        parts.push(name, JSON.stringify(rows));
      }
      db.close();
    }
    return parts.join("\n");
  });
}

/** Names of the secrets found in the browser (never their values): each in the forms the page
 * shows it (as is, without its spaces, and for the master key each 4-character group as the
 * text of an element). */
async function secretsIn(page: Page, secrets: Record<string, string | string[]>): Promise<string[]> {
  const text = await browserStores(page);
  const compact = text.replace(/\s+/g, "");
  const found: string[] = [];
  for (const [name, value] of Object.entries(secrets)) {
    const values = (Array.isArray(value) ? value : [value]).filter((v) => v.length >= 4);
    const hit = values.some((v) =>
      name === "master key group" ? text.includes(`>${v}<`) : text.includes(v) || compact.includes(v.replace(/\s+/g, "")),
    );
    if (hit) found.push(name);
  }
  return found;
}

async function stepUp(page: Page, totp: Totp, mentions: string) {
  const dialog = page.getByRole("dialog").filter({ has: page.getByTestId("stepup-summary") });
  await expect(dialog.getByTestId("stepup-summary")).toContainText(mentions);
  await dialog.getByTestId("totp-input").fill(await totp.next());
  await dialog.getByTestId("stepup-submit").click();
  await expect(dialog).toBeHidden();
}

test("setup, sign-in, users, audit, add a node, stacks, Portainer, Italian", async ({ page }) => {
  const problems = watchErrors(page);
  // P18 before sign-in: each wizard step, the restore form and the sign-in steps in both languages.
  const bare: string[] = [];
  let totp!: Totp;
  // P17: what the wizards and dialogs show once, checked gone from the browser after each.
  const shown: Record<string, string | string[]> = { password: PASSWORD, "setup code": env("FW_SETUP_CODE") };
  const leaks: string[] = [];
  const left = async (where: string) => {
    for (const name of await secretsIn(page, shown)) leaks.push(`${name} after ${where}`);
  };

  await test.step("setup wizard", async () => {
    await page.goto("/");
    await expect(page.getByTestId("step-title")).toHaveText("Setup code");
    bare.push(...(await bareProblems(page, "setup code")));
    // "Restore an existing installation": the form only (nothing is sent), then back.
    await page.getByTestId("setup-code").fill(env("FW_SETUP_CODE"));
    await page.getByTestId("restore-start").click();
    await expect(page.getByTestId("restore-key")).toBeVisible();
    bare.push(...(await bareProblems(page, "restore an existing installation")));
    await page.getByRole("button", { name: "Back" }).click();
    await expect(page.getByTestId("step-title")).toHaveText("Setup code");
    await page.getByTestId("setup-code").fill(env("FW_SETUP_CODE"));
    await page.getByRole("button", { name: "Continue" }).click();

    await expect(page.getByTestId("step-title")).toHaveText("Administrator");
    bare.push(...(await bareProblems(page, "administrator")));
    await page.getByLabel("Username", { exact: true }).fill(ADMIN);
    await page.getByLabel("Password", { exact: true }).fill(PASSWORD);
    await page.getByLabel("Repeat the password", { exact: true }).fill(PASSWORD);
    await page.getByRole("button", { name: "Create administrator" }).click();

    await expect(page.getByTestId("step-title")).toHaveText("Two-factor sign-in");
    await expect(page.getByRole("img", { name: "QR code to add Ferryway to an authenticator app" })).toBeVisible();
    totp = new Totp((await page.getByTestId("totp-secret").innerText()).replace(/\s/g, ""));
    shown["TOTP secret"] = (await page.getByTestId("totp-secret").innerText()).replace(/\s/g, "");
    expect(await secretsIn(page, { "TOTP secret": shown["TOTP secret"] }), "control: the secret is shown").toEqual(["TOTP secret"]);
    bare.push(...(await bareProblems(page, "two-factor sign-in")));
    await page.getByTestId("totp-input").fill(await totp.next());
    await page.getByRole("button", { name: "Confirm code" }).click();

    await expect(page.getByTestId("step-title")).toHaveText("Recovery codes");
    await expect(page.getByTestId("recovery-codes").locator("li")).toHaveCount(10);
    shown["recovery code"] = (await page.getByTestId("recovery-codes").locator("li > span:last-child").allInnerTexts()).map((c) => c.trim());
    expect(await secretsIn(page, { "recovery code": shown["recovery code"] }), "control: the codes are shown").toEqual(["recovery code"]);
    bare.push(...(await bareProblems(page, "recovery codes")));
    await page.getByTestId("recovery-ack").check();
    await page.getByTestId("recovery-continue").click();

    await expect(page.getByTestId("step-title")).toHaveText("Master key");
    bare.push(...(await bareProblems(page, "master key")));
    await page.getByTestId("mk-generate").click();
    const cells = page.getByTestId("mk-groups").locator("li > span:last-child");
    await expect(cells).toHaveCount(13);
    bare.push(...(await bareProblems(page, "master key shown")));
    const groups = await cells.allInnerTexts();
    shown["master key group"] = groups.map((g) => g.trim());
    shown["master key"] = [groups.map((g) => g.trim()).join("-"), groups.map((g) => g.trim()).join("")];
    expect(await secretsIn(page, { "master key group": shown["master key group"] }), "control: the key is shown").toEqual([
      "master key group",
    ]);
    await page.getByTestId("mk-ack").check();
    await page.getByTestId("mk-to-confirm").click();
    const inputs = page.locator("[data-testid^='mk-group-']");
    await expect(inputs).toHaveCount(2);
    bare.push(...(await bareProblems(page, "master key confirmation")));
    for (const input of await inputs.all()) {
      const n = Number((await input.getAttribute("data-testid"))!.replace("mk-group-", ""));
      await input.fill(groups[n - 1]!.trim());
    }
    await page.getByTestId("mk-confirm").click();

    await expect(page.getByTestId("step-title")).toHaveText("Settings");
    bare.push(...(await bareProblems(page, "settings")));
    await page.getByTestId("globals-host").fill(AGENT_HOST);
    await page.getByTestId("globals-port").fill(AGENT_PORT);
    await page.getByRole("button", { name: "Save settings" }).click();

    await expect(page.getByTestId("step-title")).toHaveText("Finish");
    bare.push(...(await bareProblems(page, "finish")));
    await page.getByTestId("finish").click();
    await expect(page.getByTestId("setup-done")).toBeVisible();
    await left("the setup wizard");
    bare.push(...(await bareProblems(page, "setup done")));
    await page.getByRole("button", { name: "Go to sign in" }).click();
  });

  await test.step("sign in with password and TOTP", async () => {
    await expect(page.getByTestId("login-title")).toHaveText("Sign in to Ferryway");
    bare.push(...(await bareProblems(page, "sign in")));
    await page.getByTestId("login-username").fill(ADMIN);
    await page.getByTestId("login-password").fill(PASSWORD);
    await page.getByTestId("login-submit").click();
    await expect(page.getByTestId("login-title")).toHaveText("Two-factor code");
    bare.push(...(await bareProblems(page, "sign-in code")));
    await page.getByTestId("totp-input").fill(await totp.next());
    await page.getByTestId("code-submit").click();
    // The user menu on the right of the top bar names the signed-in user.
    const userMenu = page.getByTestId("user-menu");
    await expect(userMenu).toContainText(ADMIN);
    await userMenu.click();
    await expect(page.getByTestId("user-menu-content")).toContainText(`Signed in as ${ADMIN}`);
    await page.keyboard.press("Escape");
    await expect(page.getByTestId("user-menu-content")).toBeHidden();
    await left("the sign-in");
  });

  await test.step("users and audit pages", async () => {
    await nav(page, "Users and access");
    await expect(page.getByRole("heading", { name: "Users", level: 1 })).toBeVisible();
    await expect(page.getByTestId(`user-row-${ADMIN}`)).toContainText("Administrator");

    await nav(page, "Audit log");
    await expect(page.getByRole("heading", { name: "Audit log", level: 1 })).toBeVisible();
    const table = page.getByTestId("audit-table");
    await expect(table).toContainText("setup.finish");
    await expect(table).toContainText("auth.login");
  });

  await test.step("add a node and run the shown command", async () => {
    await nav(page, "Nodes");
    await expect(page.getByTestId("nodes-empty")).toBeVisible();
    await page.getByTestId("node-add").click();
    await page.getByTestId("node-name").fill(NODE);
    await expect(page.getByTestId("method-portainer").locator("input")).toBeDisabled();
    await expect(page.getByTestId("method-portainer")).toContainText("Connect a Portainer instance first");
    await page.getByTestId("node-add-submit").click();

    const panel = page.getByTestId("enrollment-panel");
    await expect(panel).toBeVisible();
    await expect(page.getByTestId("enrol-countdown")).toContainText(/Valid for 1[45]:/);
    // Inside a closed <details>: compare the text content.
    await expect(page.getByTestId("enrol-url")).toHaveText(`https://${AGENT_HOST}:${AGENT_PORT}`);
    const command = (await page.getByTestId("command-text").innerText()).trim();
    expect(command).toMatch(/^docker run -d /);
    const token = /FERRYWAY_ENROLL_TOKEN=(\S+)/.exec(command)?.[1] ?? "";
    expect(token.length, "the enrolment token in the shown command").toBeGreaterThan(20);
    shown["enrolment token"] = token;
    expect(await secretsIn(page, { "enrolment token": token }), "control: the token is shown").toEqual(["enrolment token"]);
    execFileSync("python3", [RUN_AGENT, "run-agent", "agent-ui"], { input: command, stdio: ["pipe", "inherit", "inherit"] });

    await expect(page.getByTestId("enrol-connected")).toBeVisible({ timeout: 90_000 });
    await page.getByTestId("enrol-close").click();
    await expect(page.getByTestId(`node-row-${NODE}`)).toContainText("Connected");
    await left("the add-node dialog");
  });

  await test.step("stacks page: a Compose project and a standalone container", async () => {
    await nav(page, "Stacks");
    await expect(page.getByRole("heading", { name: "Stacks", level: 1 })).toBeVisible();
    // The agent sends its inventory right after connecting.
    const app = page.getByTestId(`stack-row-${APP}`);
    await expect(app).toBeVisible({ timeout: 60_000 });
    await expect(app.getByTestId("stack-kind")).toHaveText("Compose project");
    await expect(app.getByTestId("badge-database")).toBeVisible();
    await expect(app.getByTestId("stack-containers")).toContainText("2");
    const single = page.getByTestId(`stack-row-${SINGLE}`);
    await expect(single.getByTestId("stack-kind")).toHaveText("Container");
    await expect(page.getByTestId("stack-row-ferryway-agent")).toHaveCount(0);
  });

  await test.step("stack detail: include/exclude choices persist", async () => {
    await page.getByTestId(`stack-row-${APP}`).getByRole("link", { name: APP }).click();
    await expect(page.getByTestId("stack-name")).toHaveText(APP);
    const data = page.getByTestId("include-/srv/fw-e2e/app/data");
    await expect(data).toHaveAttribute("aria-checked", "true");
    await expect(page.getByTestId("component-bind-/run/docker.sock").getByTestId("locked")).toBeVisible();
    await data.click();
    await expect(data).toHaveAttribute("aria-checked", "false");
    await page.reload();
    await expect(page.getByTestId("include-/srv/fw-e2e/app/data")).toHaveAttribute("aria-checked", "false");

    // The standalone container is a backup unit of its own, with the same choices.
    await nav(page, "Stacks");
    await page.getByTestId(`stack-row-${SINGLE}`).getByRole("link", { name: SINGLE }).click();
    await expect(page.getByTestId("stack-name")).toHaveText(SINGLE);
    const volume = page.getByTestId("include-fw-e2e-single-data");
    await volume.click();
    await expect(volume).toHaveAttribute("aria-checked", "false");
    await page.reload();
    await expect(page.getByTestId("include-fw-e2e-single-data")).toHaveAttribute("aria-checked", "false");
  });

  await test.step("definition: masked view, clear view only with the step-up code", async () => {
    await nav(page, "Stacks");
    await page.getByTestId(`stack-row-${APP}`).getByRole("link", { name: APP }).click();
    await page.getByTestId("tab-definition").click();
    // The central reads the definition of a new stack by itself.
    await expect(page.getByTestId("version-1")).toBeVisible({ timeout: 90_000 });
    await expect(page.getByTestId("definition-source")).toContainText("Compose files");
    await page.getByTestId("view-1").click();
    const masked = page.getByTestId("masked-text");
    await expect(masked.first()).toBeVisible();
    await expect(page.getByTestId("shown-view")).toContainText("APP_SECRET");
    await expect(page.getByTestId("shown-view")).not.toContainText(env("FW_APP_SECRET"));

    await page.getByTestId("reveal-1").click();
    await expect(page.getByTestId("revealed-text")).toHaveCount(0);
    await stepUp(page, totp, APP);
    await expect(page.getByTestId("shown-clear")).toContainText(env("FW_APP_SECRET"));
    shown["definition secret"] = env("FW_APP_SECRET");
    expect(await secretsIn(page, { "definition secret": env("FW_APP_SECRET") }), "control: the value is shown").toEqual([
      "definition secret",
    ]);
    // Leaving the tab clears the content.
    await page.getByTestId("tab-components").click();
    await page.getByTestId("tab-definition").click();
    await expect(page.getByTestId("shown-clear")).toHaveCount(0);
    await left("the clear view of the definition");
  });

  await test.step("Portainer instance form (pinned certificate)", async () => {
    await nav(page, "Portainer");
    await page.getByTestId("portainer-add").click();
    const form = page.getByTestId("portainer-form");
    await form.getByTestId("portainer-name").fill(INSTANCE);
    await form.getByTestId("portainer-url").fill(env("FW_PORTAINER_URL"));
    await form.getByTestId("portainer-key").fill(env("FW_PORTAINER_KEY"));
    shown["Portainer key"] = env("FW_PORTAINER_KEY");
    expect(await secretsIn(page, { "Portainer key": env("FW_PORTAINER_KEY") }), "control: the key is typed").toEqual([
      "Portainer key",
    ]);
    await form.getByTestId("tls-pinned").check();
    await form.getByTestId("cert-fetch").click();
    await expect(form.getByTestId("cert-fingerprint")).toHaveText(/^[0-9a-f]{64}$/);
    await form.getByTestId("cert-trust").check();
    await form.getByTestId("portainer-submit").click();
    const row = page.getByTestId(`portainer-${INSTANCE}`);
    await expect(row).toContainText(env("FW_PORTAINER_VERSION"));
    await left("the Portainer instance form");
    await page.getByTestId(`portainer-envs-${INSTANCE}`).click();
    // The local-socket environment is the node's engine: matched by engine ID.
    await expect(page.getByTestId("environment-fw-e2e-local").getByTestId("environment-node")).toContainText(NODE, {
      timeout: 60_000,
    });
  });

  await test.step("schedules: one made in the editor; restore and activity pages", async () => {
    await nav(page, "Schedules");
    await expect(page.getByRole("heading", { name: "Schedules", level: 1 })).toBeVisible();
    await page.getByTestId("schedule-add").click();
    const editor = page.getByTestId("schedule-editor");
    await editor.getByTestId("editor-name").fill(SCHEDULE);
    await editor.getByTestId("editor-time").fill("03:30");
    await editor.getByTestId("editor-every-day").click();
    // A new schedule starts from the whole node: this one takes one stack.
    await expect(editor.getByTestId("scope-node")).toBeChecked();
    await editor.getByTestId("scope-some").check();
    // The list keeps the node's stacks: take them all out, then add the one.
    const listed = editor.locator('[data-testid^="editor-item-"]');
    await expect(listed).not.toHaveCount(0);
    for (let left = await listed.count(); left > 0; left--) {
      await listed.first().getByRole("button", { name: /^Remove/ }).click();
      await expect(listed).toHaveCount(left - 1);
    }
    await editor.getByTestId("editor-pick").selectOption({ label: APP });
    await editor.getByTestId("editor-add").click();
    await expect(editor.getByTestId("editor-item-0")).toContainText(APP);
    // Disabled: the schedule must not fire while the test runs.
    await editor.getByTestId("editor-enabled").uncheck();
    await editor.getByTestId("editor-save").click();
    await expect(editor).toBeHidden();
    // A new schedule opens its page: the stack in order, the next runs listed.
    const detail = page.getByTestId("schedule-detail");
    await expect(detail.getByRole("heading", { level: 1 })).toContainText(SCHEDULE);
    await expect(detail).toContainText(APP);
    await nav(page, "Schedules");
    await expect(page.getByTestId("schedules-table")).toContainText(SCHEDULE);
    await nav(page, "Restore");
    await expect(page.getByRole("heading", { name: "Restore", level: 1 })).toBeVisible();
    await nav(page, "Activity");
    await expect(page.getByRole("heading", { level: 1 })).toBeVisible();
  });

  // Every route of the router, with data behind the detail pages: a local destination, then
  // the schedule run now (an operation, a copy, a scheduled run and its summary alert), and a restore
// plan made from that copy (never started).
  const paths: string[] = [];
  let restoreId = "";
  await test.step("seed data for the detail pages", async () => {
    const dest = await api(
      page,
      "POST",
      "/destinations",
      { kind: "local", root: "ferryway", params: { path: "/srv/ferryway-backup" }, name: "local-example" },
    );
    const stacks: { id: string; name: string }[] = await api(page, "GET", "/stacks");
    const app = stacks.find((s) => s.name === APP)!;
    await api(page, "PUT", `/stacks/${app.id}/destination`, { destination_id: dest.id });
    const schedules: { id: string; name: string }[] = await api(page, "GET", "/schedules");
    const schedule = schedules.find((r) => r.name === SCHEDULE)!;
    const { run_id: runId } = await api(page, "POST", `/schedules/${schedule.id}/run`);
    // Not asserted here: whatever its outcome, the run and its operation have pages.
    await expect
      .poll(async () => (await api(page, "GET", `/schedules/${schedule.id}/runs`))[0]?.finished_at ?? null, {
        timeout: 5 * 60_000,
        intervals: [2_000],
      })
      .not.toBeNull();
    const ops = (await api(page, "GET", "/operations?limit=1")).items as { id: string }[];
    expect(ops[0], "an operation for /activity/:id").toBeTruthy();
    // The run's summary (one-shot: listed with the closed alerts), raised once the run ends.
    let alertId = "";
    await expect
      .poll(
        async () => {
          for (const state of ["open", "closed"]) {
            const items = (await api(page, "GET", `/alerts?state=${state}&limit=1`)).items as { id: string }[];
            if (items[0]) return (alertId = items[0].id);
          }
          return "";
        },
        { message: "an alert for /alerts/:id", timeout: 60_000, intervals: [1_000] },
      )
      .not.toBe("");
    // A restore plan (never started) from the run's copy, for /restores/:id; discarded after
    // the walks.
    // The copy is "ok" once the central's metadata step after the run is done.
    let copyId = "";
    await expect
      .poll(
        async () => {
          const copies: { id: string; status: string }[] = await api(page, "GET", `/stacks/${app.id}/copies`);
          return (copyId = copies.find((c) => c.status === "ok")?.id ?? "");
        },
        { message: "a copy of the run for a restore plan", timeout: 2 * 60_000, intervals: [1_000] },
      )
      .not.toBe("");
    const plan = await api(page, "POST", "/restores", { stack_id: app.id, copy_id: copyId, mode: "in_place" });
    restoreId = plan.restore_id;
    await expect
      .poll(async () => (await api(page, "GET", `/restores/${restoreId}`)).checks_pending, {
        timeout: 2 * 60_000,
        intervals: [1_000],
      })
      .toBe(false);
    paths.push(
      "/",
      "/nodes",
      "/stacks",
      `/stacks/${app.id}`,
      `/stacks/${app.id}/restore`,
      "/destinations",
      "/users",
      "/audit",
      "/account",
      "/account/security",
      "/account/overview",
      "/portainer",
      "/protection",
      "/telemetry",
      "/activity",
      "/alerts",
      "/schedules",
      `/schedules/${schedule.id}`,
      `/schedule-runs/${runId}`,
      "/restores",
      `/restores/${restoreId}`,
      // The central's own answers: no migration yet, no node to receive the stack.
      "/migrations",
      `/stacks/${app.id}/migrate`,
      ...EXAMPLES.map((name) => `/migrations/${exampleId(name)}`),
      `/activity/${ops[0]!.id}`,
      `/alerts/${alertId}`,
      "/no-such-page",
    );
  });

  await test.step("answer the detail of the example migrations", async () => {
    for (const name of EXAMPLES) {
      await page.route(`**/api/v1/migrations/${exampleId(name)}`, (route) => route.fulfill({ json: example(name, Date.now()) }));
    }
    // With the real central: the only node holds the stack, so the arrival page offers none.
    await page.goto(paths.find((p) => p.endsWith("/migrate"))!);
    await expect(page.getByTestId("migration-target-title")).toContainText(APP);
    await expect(page.getByTestId("migration-target-none")).toBeVisible();
  });

  await test.step("every screen in English (P18)", async () => {
    expect(await walk(page, "en", paths)).toEqual([]);
  });

  await test.step("Italian interface", async () => {
    await page.goto("/account");
    await page.getByRole("radio", { name: "Italiano" }).check();
    await page.getByTestId("language-save").click();
    await nav(page, "Nodi");
    await expect(page.getByRole("heading", { name: "Nodi", level: 1 })).toBeVisible();
    const row = page.getByTestId(`node-row-${NODE}`);
    await expect(row).toContainText("Collegato");
    await expect(page.getByRole("columnheader", { name: "Stato" })).toBeVisible();
    await expect(page.getByTestId("node-add")).toContainText("Aggiungi nodo");
    await nav(page, "Pianificazioni");
    await expect(page.getByRole("heading", { name: "Pianificazioni", level: 1 })).toBeVisible();
    await expect(page.getByTestId("schedules-table")).toContainText(SCHEDULE);
    await nav(page, "Ripristino");
    await expect(page.getByRole("heading", { name: "Ripristino", level: 1 })).toBeVisible();
    await nav(page, "Migrazione");
    await expect(page.getByRole("heading", { name: "Migrazione", level: 1 })).toBeVisible();
    await expect(page.getByTestId("migrations-empty")).toBeVisible();
  });

  await test.step("every screen in Italian (P18)", async () => {
    expect(await walk(page, "it", paths)).toEqual([]);
    expect((await api(page, "POST", `/restores/${restoreId}/cancel`)).state).toBe("discarded");
    await page.goto("/nodes");
    await expect(page.getByRole("heading", { name: "Nodi", level: 1 })).toBeVisible();
  });

  await test.step("revoke and delete the node (Italian interface)", async () => {
    const row = page.getByTestId(`node-row-${NODE}`);
    await page.getByTestId(`revoke-${NODE}`).click();
    await page.getByTestId("typed-name").fill(NODE);
    await page.getByTestId("typed-submit").click();
    await stepUp(page, totp, NODE);
    await expect(row).toContainText("Revocato");
    // The command that removes the agent is shown right after the revocation too.
    await expect(page.getByTestId("command-text")).toHaveText(
      "docker rm -f ferryway-agent && docker volume rm ferryway-agent-state",
    );
    await page.getByTestId("removal-close").click();

    await page.getByTestId(`delete-${NODE}`).click();
    // Linked to the Portainer environment: keep the command path here (the agent container
    // of this test has another name than the one Portainer would remove).
    await page.getByTestId("delete-portainer").uncheck();
    await page.getByTestId("typed-name").fill(NODE);
    await page.getByTestId("typed-submit").click();
    await stepUp(page, totp, NODE);
    await expect(page.getByTestId("command-text")).toHaveText(
      "docker rm -f ferryway-agent && docker volume rm ferryway-agent-state",
    );
    await expect(row).toHaveCount(0);
  });

  await left("the end of the test");
  expect(leaks).toEqual([]);
  expect(bare).toEqual([]);
  expect(problems).toEqual([]);
});
