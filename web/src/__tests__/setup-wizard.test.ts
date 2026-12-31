import { flushPromises, type VueWrapper } from "@vue/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import { saveBlob } from "@/lib/download";
import SetupView from "@/views/SetupView.vue";
import { mockApi, mountApp } from "./helpers";

vi.mock("@/lib/download", () => ({ saveBlob: vi.fn() }));

// Obviously fake values.
const SETUP_CODE = "TEST-SETU-PCOD-E000";
const OTPAUTH = "otpauth://totp/Ferryway:admin-example?secret=JBSWY3DPEHPK3PXP&issuer=Ferryway";
const RECOVERY = Array.from({ length: 10 }, (_, i) => `FAKE-REC${i}`);
const MASTER_KEY = "AAAA-BBBB-CCCC-DDDD-EEEE-FFFF-GGGG-HHHH-IIII-JJJJ-KKKK-LLLL-MMMM";

async function type(w: VueWrapper, testid: string, value: string) {
  await w.get(`[data-testid="${testid}"]`).setValue(value);
}
async function submitForm(w: VueWrapper) {
  await w.get("form").trigger("submit");
  await flushPromises();
}
const title = (w: VueWrapper) => w.get('[data-testid="step-title"]').text();

afterEach(() => vi.unstubAllGlobals());

describe("setup wizard", () => {
  it("walks through the 7 steps and sends the setup code with every call", async () => {
    const api = mockApi({
      "GET /setup/status": { body: { mode: "setup", step: "admin" } },
      "POST /setup/admin": { status: 201, body: { otpauth: OTPAUTH, secret: "JBSWY3DPEHPK3PXP" } },
      "POST /setup/admin/totp": { body: { recovery_codes: RECOVERY } },
      "POST /setup/master-key": { status: 201, body: { master_key: MASTER_KEY, confirm_groups: [2, 7] } },
      "POST /setup/master-key/confirm": { status: 204 },
      "POST /setup/globals": { status: 204 },
      "POST /setup/finish": { status: 204 },
    });
    const { wrapper: w } = await mountApp(SetupView, { path: "/setup" });

    // 1. Setup code
    expect(title(w)).toBe("Setup code");
    expect(w.text()).toContain("Step 1 of 7");
    const restore = w.findAll("button").find((b) => b.text().includes("Restore an existing installation"));
    expect(restore?.attributes("disabled")).toBeUndefined();
    await type(w, "setup-code", SETUP_CODE.toLowerCase());
    await submitForm(w);

    // 2. Administrator, with client-side checks first
    expect(title(w)).toBe("Administrator");
    await type(w, "admin-username", "admin-example");
    await type(w, "admin-password", "short");
    await type(w, "admin-confirm", "short");
    await submitForm(w);
    expect(w.text()).toContain("The password is too short");
    expect(api.find("POST", "/setup/admin")).toHaveLength(0);
    await type(w, "admin-password", "fake-password-for-tests");
    await type(w, "admin-confirm", "fake-password-for-tests");
    await submitForm(w);
    const [adminCall] = api.find("POST", "/setup/admin");
    expect(adminCall?.headers["x-setup-code"]).toBe(SETUP_CODE);
    expect(adminCall?.headers["x-requested-with"]).toBe("ferryway");
    expect(adminCall?.body).toEqual({ username: "admin-example", password: "fake-password-for-tests" });

    // 3. TOTP enrolment: QR code and the secret as text
    expect(title(w)).toBe("Two-factor sign-in");
    expect(w.get('[data-testid="qr-code"]').attributes("src")).toMatch(/^data:image\/svg\+xml/);
    expect(w.get('[data-testid="totp-secret"]').text()).toBe("JBSW Y3DP EHPK 3PXP");
    await type(w, "totp-input", "123 456");
    await submitForm(w);
    expect(api.find("POST", "/setup/admin/totp")[0]?.body).toEqual({ code: "123456" });

    // 4. Recovery codes, shown once; continue needs the acknowledgement
    expect(title(w)).toBe("Recovery codes");
    expect(w.get('[data-testid="recovery-codes"]').findAll("li")).toHaveLength(10);
    expect(w.get('[data-testid="recovery-continue"]').attributes("disabled")).toBeDefined();
    await w.get('[data-testid="recovery-ack"]').setValue(true);
    await w.get('[data-testid="recovery-continue"]').trigger("click");
    await flushPromises();
    expect(w.text()).not.toContain("FAKE-REC0");

    // 5. Master key: shown once, then two groups typed back
    expect(title(w)).toBe("Master key");
    await w.get('[data-testid="mk-generate"]').trigger("click");
    await flushPromises();
    const groups = w.get('[data-testid="mk-groups"]').findAll("li");
    expect(groups).toHaveLength(13);
    expect(groups[0]?.text()).toContain("AAAA");
    expect(w.get('[data-testid="mk-to-confirm"]').attributes("disabled")).toBeDefined();
    // The download is the key alone, as the restore of an installation asks for it.
    vi.mocked(saveBlob).mockClear();
    await w.get('[data-testid="mk-download"]').trigger("click");
    const [blob, name] = vi.mocked(saveBlob).mock.calls[0]!;
    expect(name).toBe("ferryway-master-key.txt");
    expect((await blob.text()).trim()).toBe(MASTER_KEY);
    await w.get('[data-testid="mk-ack"]').setValue(true);
    await w.get('[data-testid="mk-to-confirm"]').trigger("click");
    expect(w.find('[data-testid="mk-groups"]').exists()).toBe(false);
    // The central numbers groups from 1, as the key display does: the label shown is the
    // number of the group to retype, and the body uses the same numbers.
    const shownKey = MASTER_KEY.split("-");
    for (const n of [2, 7]) {
      const field = w.get(`[data-testid="mk-group-${n}"]`);
      const label = w.get(`label[for="${field.attributes("id")}"]`).text();
      expect(label).toContain(`Group ${n}`);
      await field.setValue(shownKey[n - 1]!.toLowerCase());
    }
    // The key is never shown again: a lost copy means a new key.
    expect(w.text()).not.toContain("Show the key again");
    await w.get('[data-testid="mk-regenerate"]').trigger("click");
    await flushPromises();
    expect(api.find("POST", "/setup/master-key").map((c) => c.body)).toEqual([{ replace: false }, { replace: true }]);
    expect((w.get('[data-testid="mk-ack"]').element as HTMLInputElement).checked).toBe(false);
    await w.get('[data-testid="mk-ack"]').setValue(true);
    await w.get('[data-testid="mk-to-confirm"]').trigger("click");
    await type(w, "mk-group-2", "bbbb");
    await type(w, "mk-group-7", "gggg");
    await submitForm(w);
    expect(api.find("POST", "/setup/master-key/confirm")[0]?.body).toEqual({ groups: { "2": "BBBB", "7": "GGGG" } });

    // 6. Global settings
    expect(title(w)).toBe("Settings");
    expect(w.text()).not.toContain("MMMM");
    await type(w, "globals-host", "central.example.test");
    await type(w, "globals-port", "70000");
    await submitForm(w);
    expect(w.text()).toContain("between 1 and 65535");
    await type(w, "globals-port", "8443");
    await submitForm(w);
    const globals = api.find("POST", "/setup/globals")[0]?.body as Record<string, unknown>;
    expect(globals).toMatchObject({ agent_host: "central.example.test", agent_port: 8443, language: "en" });
    expect(typeof globals.timezone).toBe("string");

    // 7. Finish
    expect(title(w)).toBe("Finish");
    await w.get('[data-testid="finish"]').trigger("click");
    await flushPromises();
    expect(w.find('[data-testid="setup-done"]').exists()).toBe(true);
    expect(w.find('[data-testid="setup-done"] [data-illustration="setup-complete"]').exists()).toBe(true);
    for (const c of api.calls.filter((c) => c.method === "POST")) {
      expect(c.headers["x-setup-code"]).toBe(SETUP_CODE);
    }
    w.unmount();
  });

  it("returns to the first step when the setup code is refused", async () => {
    mockApi({
      "GET /setup/status": { body: { mode: "setup", step: "admin" } },
      "POST /setup/admin": { status: 401, body: { detail: "invalid_setup_code" } },
    });
    const { wrapper: w } = await mountApp(SetupView, { path: "/setup" });
    await type(w, "setup-code", "WRONG-CODE");
    await submitForm(w);
    await type(w, "admin-username", "admin-example");
    await type(w, "admin-password", "fake-password-for-tests");
    await type(w, "admin-confirm", "fake-password-for-tests");
    await submitForm(w);
    expect(title(w)).toBe("Setup code");
    expect(w.text()).toContain("The setup code was not accepted");
    w.unmount();
  });

  it("checks the agent host like the central does", async () => {
    const api = mockApi({ "GET /setup/status": { body: { mode: "setup", step: "globals" } } });
    const { wrapper: w } = await mountApp(SetupView, { path: "/setup" });
    await type(w, "setup-code", SETUP_CODE);
    await submitForm(w);
    await type(w, "globals-host", "under_score.example.test");
    await type(w, "globals-port", "8443");
    await submitForm(w);
    expect(w.text()).toContain("letters without accents, digits");
    expect(api.find("POST", "/setup/globals")).toHaveLength(0);
    w.unmount();
  });

  it("goes back to creating a master key when the key file was deleted", async () => {
    const api = mockApi({
      "GET /setup/status": { body: { mode: "setup", step: "master_key_confirm", confirm_groups: [3, 9] } },
      "POST /setup/master-key/confirm": {
        status: 409,
        body: { detail: "the master key file is missing", code: "master_key_missing" },
      },
      "POST /setup/master-key": { body: { master_key: MASTER_KEY, confirm_groups: [1, 4] } },
    });
    const { wrapper: w } = await mountApp(SetupView, { path: "/setup" });
    await type(w, "setup-code", SETUP_CODE);
    await submitForm(w);
    expect(w.text()).toContain("If you did not save it, create a new key.");
    await type(w, "mk-group-3", "CCCC");
    await type(w, "mk-group-9", "IIII");
    await submitForm(w);
    expect(w.text()).toContain("The master key file is missing on the server");
    await w.get('[data-testid="mk-generate"]').trigger("click");
    await flushPromises();
    expect(api.find("POST", "/setup/master-key")).toHaveLength(1);
    expect(w.get('[data-testid="mk-groups"]').findAll("li")).toHaveLength(13);
    w.unmount();
  });

  it.each([
    [{ agent_host: "agents.example.test", agent_port: 443 }, "agents.example.test", "443"],
    // jsdom's page is on localhost, which means nothing to other nodes.
    [{ agent_host: null, agent_port: 8443 }, "", "8443"],
  ])("proposes the address for the agents: %o", async (proposed, host, port) => {
    mockApi({ "GET /setup/status": { body: { mode: "setup", step: "globals", ...proposed } } });
    const { wrapper: w } = await mountApp(SetupView, { path: "/setup" });
    await type(w, "setup-code", SETUP_CODE);
    await submitForm(w);
    expect((w.get('[data-testid="globals-host"]').element as HTMLInputElement).value).toBe(host);
    expect((w.get('[data-testid="globals-port"]').element as HTMLInputElement).value).toBe(port);
    w.unmount();
  });

  it("resumes an interrupted setup at the step reported by the server", async () => {
    mockApi({ "GET /setup/status": { body: { mode: "setup", step: "globals" } } });
    const { wrapper: w } = await mountApp(SetupView, { path: "/setup" });
    expect(w.text()).toContain("continue from step 6");
    await type(w, "setup-code", SETUP_CODE);
    await submitForm(w);
    expect(title(w)).toBe("Settings");
    w.unmount();
  });

  it("offers to create the administrator again when the TOTP key is no longer shown", async () => {
    const api = mockApi({
      "GET /setup/status": { body: { mode: "setup", step: "admin_totp" } },
      "POST /setup/admin": { body: { otpauth: OTPAUTH, secret: "JBSWY3DPEHPK3PXP" } },
    });
    const { wrapper: w } = await mountApp(SetupView, { path: "/setup" });
    await type(w, "setup-code", SETUP_CODE);
    await submitForm(w);
    expect(title(w)).toBe("Two-factor sign-in");
    expect(w.text()).toContain("create the administrator again");
    expect(w.text()).not.toContain("empty data folder");
    await w.get('[data-testid="totp-recreate"]').trigger("click");
    await flushPromises();
    expect(title(w)).toBe("Administrator");
    await type(w, "admin-username", "admin-example");
    await type(w, "admin-password", "fake-password-for-tests");
    await type(w, "admin-confirm", "fake-password-for-tests");
    await submitForm(w);
    expect(api.find("POST", "/setup/admin")).toHaveLength(1);
    expect(title(w)).toBe("Two-factor sign-in");
    expect(w.get('[data-testid="totp-secret"]').text()).toBe("JBSW Y3DP EHPK 3PXP");
    w.unmount();
  });
});
