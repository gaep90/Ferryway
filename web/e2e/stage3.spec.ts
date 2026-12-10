// Stage 2 + 3 through the browser against the real central (./dev e2e-ui): setup wizard,
// sign-in with password + TOTP, users and audit pages, adding a node with the command the UI
// shows (run as a real agent container), the node connected, then the Italian interface.
//
// Values are invented; the password is generated per run. Environment (set by tests/e2e/run.py):
// FW_SETUP_CODE, FW_PROJECT, FW_AGENT_HOST, FW_AGENT_PORT.
import { execFileSync } from "node:child_process";
import { createHmac, randomBytes } from "node:crypto";
import { fileURLToPath } from "node:url";
import { expect, test, type Page } from "@playwright/test";

const ADMIN = "admin-example";
const PASSWORD = `e2e-${randomBytes(18).toString("base64url")}`;
const NODE = "node-example-ui";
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

async function nav(page: Page, name: string) {
  await page.getByRole("navigation").getByRole("link", { name, exact: true }).click();
}

async function stepUp(page: Page, totp: Totp, mentions: string) {
  const dialog = page.getByRole("dialog").filter({ has: page.getByTestId("stepup-summary") });
  await expect(dialog.getByTestId("stepup-summary")).toContainText(mentions);
  await dialog.getByTestId("totp-input").fill(await totp.next());
  await dialog.getByTestId("stepup-submit").click();
  await expect(dialog).toBeHidden();
}

test("setup, sign-in, users, audit, add a node, Italian", async ({ page }) => {
  const problems = watchErrors(page);
  let totp!: Totp;

  await test.step("setup wizard", async () => {
    await page.goto("/");
    await expect(page.getByTestId("step-title")).toHaveText("Setup code");
    await page.getByTestId("setup-code").fill(env("FW_SETUP_CODE"));
    await page.getByRole("button", { name: "Continue" }).click();

    await expect(page.getByTestId("step-title")).toHaveText("Administrator");
    await page.getByLabel("Username", { exact: true }).fill(ADMIN);
    await page.getByLabel("Password", { exact: true }).fill(PASSWORD);
    await page.getByLabel("Repeat the password", { exact: true }).fill(PASSWORD);
    await page.getByRole("button", { name: "Create administrator" }).click();

    await expect(page.getByTestId("step-title")).toHaveText("Two-factor sign-in");
    await expect(page.getByRole("img", { name: "QR code to add Ferryway to an authenticator app" })).toBeVisible();
    totp = new Totp((await page.getByTestId("totp-secret").innerText()).replace(/\s/g, ""));
    await page.getByTestId("totp-input").fill(await totp.next());
    await page.getByRole("button", { name: "Confirm code" }).click();

    await expect(page.getByTestId("step-title")).toHaveText("Recovery codes");
    await expect(page.getByTestId("recovery-codes").locator("li")).toHaveCount(10);
    await page.getByTestId("recovery-ack").check();
    await page.getByTestId("recovery-continue").click();

    await expect(page.getByTestId("step-title")).toHaveText("Master key");
    await page.getByTestId("mk-generate").click();
    const cells = page.getByTestId("mk-groups").locator("li > span:last-child");
    await expect(cells).toHaveCount(13);
    const groups = await cells.allInnerTexts();
    await page.getByTestId("mk-ack").check();
    await page.getByTestId("mk-to-confirm").click();
    const inputs = page.locator("[data-testid^='mk-group-']");
    await expect(inputs).toHaveCount(2);
    for (const input of await inputs.all()) {
      const n = Number((await input.getAttribute("data-testid"))!.replace("mk-group-", ""));
      await input.fill(groups[n - 1]!.trim());
    }
    await page.getByTestId("mk-confirm").click();

    await expect(page.getByTestId("step-title")).toHaveText("Settings");
    await page.getByTestId("globals-host").fill(AGENT_HOST);
    await page.getByTestId("globals-port").fill(AGENT_PORT);
    await page.getByRole("button", { name: "Save settings" }).click();

    await expect(page.getByTestId("step-title")).toHaveText("Finish");
    await page.getByTestId("finish").click();
    await expect(page.getByTestId("setup-done")).toBeVisible();
    await page.getByRole("button", { name: "Go to sign in" }).click();
  });

  await test.step("sign in with password and TOTP", async () => {
    await expect(page.getByTestId("login-title")).toHaveText("Sign in to Ferryway");
    await page.getByTestId("login-username").fill(ADMIN);
    await page.getByTestId("login-password").fill(PASSWORD);
    await page.getByTestId("login-submit").click();
    await expect(page.getByTestId("login-title")).toHaveText("Two-factor code");
    await page.getByTestId("totp-input").fill(await totp.next());
    await page.getByTestId("code-submit").click();
    await expect(page.getByText(`Signed in as ${ADMIN}`)).toBeVisible();
  });

  await test.step("users and audit pages", async () => {
    await nav(page, "Users");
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
    await expect(page.getByTestId("method-portainer")).toContainText("Available later");
    await page.getByTestId("node-add-submit").click();

    await stepUp(page, totp, NODE);

    const panel = page.getByTestId("enrollment-panel");
    await expect(panel).toBeVisible();
    await expect(page.getByTestId("enrol-countdown")).toContainText(/Valid for 1[45]:/);
    // Inside a closed <details>: compare the text content.
    await expect(page.getByTestId("enrol-url")).toHaveText(`https://${AGENT_HOST}:${AGENT_PORT}`);
    const command = (await page.getByTestId("command-text").innerText()).trim();
    expect(command).toMatch(/^docker run -d /);
    execFileSync("python3", [RUN_AGENT, "run-agent", "agent-ui"], { input: command, stdio: ["pipe", "inherit", "inherit"] });

    await expect(page.getByTestId("enrol-connected")).toBeVisible({ timeout: 90_000 });
    await page.getByTestId("enrol-close").click();
    await expect(page.getByTestId(`node-row-${NODE}`)).toContainText("Connected");
  });

  await test.step("Italian interface", async () => {
    await nav(page, "Settings");
    await page.getByRole("radio", { name: "Italiano" }).check();
    await page.getByTestId("language-save").click();
    await nav(page, "Nodi");
    await expect(page.getByRole("heading", { name: "Nodi", level: 1 })).toBeVisible();
    const row = page.getByTestId(`node-row-${NODE}`);
    await expect(row).toContainText("Collegato");
    await expect(page.getByRole("columnheader", { name: "Stato" })).toBeVisible();
    await expect(page.getByTestId("node-add")).toContainText("Aggiungi nodo");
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
    await page.getByTestId("typed-name").fill(NODE);
    await page.getByTestId("typed-submit").click();
    await stepUp(page, totp, NODE);
    await expect(page.getByTestId("command-text")).toHaveText(
      "docker rm -f ferryway-agent && docker volume rm ferryway-agent-state",
    );
    await expect(row).toHaveCount(0);
  });

  expect(problems).toEqual([]);
});
