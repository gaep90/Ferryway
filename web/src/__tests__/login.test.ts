import { flushPromises, type VueWrapper } from "@vue/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import { useAuthStore } from "@/stores/auth";
import LoginView from "@/views/LoginView.vue";
import { ADMIN, mockApi, mountApp } from "./helpers";

const OTPAUTH = "otpauth://totp/Ferryway:admin-example?secret=JBSWY3DPEHPK3PXP&issuer=Ferryway";

async function signInWithPassword(w: VueWrapper, password = "fake-password-for-tests") {
  await w.get('[data-testid="login-username"]').setValue("admin-example");
  await w.get('[data-testid="login-password"]').setValue(password);
  await w.get("form").trigger("submit");
  await flushPromises();
}
async function enterCode(w: VueWrapper, code: string) {
  await w.get("input").setValue(code);
  await w.get("form").trigger("submit");
  await flushPromises();
}
const heading = (w: VueWrapper) => w.get('[data-testid="login-title"]').text();

afterEach(() => vi.unstubAllGlobals());

describe("login", () => {
  it("asks for the password, then the code, then opens the requested page", async () => {
    const api = mockApi({
      "POST /auth/login": { body: { challenge_id: "challenge-example", purpose: "login" } },
      "POST /auth/mfa": { body: ADMIN },
    });
    const { wrapper: w, router } = await mountApp(LoginView, { path: "/login?redirect=/users" });
    expect(heading(w)).toBe("Sign in to Ferryway");
    await signInWithPassword(w);
    expect(api.find("POST", "/auth/login")[0]?.body).toEqual({ username: "admin-example", password: "fake-password-for-tests" });
    expect(heading(w)).toBe("Two-factor code");
    expect(w.find('[data-testid="login-password"]').exists()).toBe(false);

    await enterCode(w, "12345");
    expect(w.text()).toContain("Enter the 6 digits");
    expect(api.find("POST", "/auth/mfa")).toHaveLength(0);

    await enterCode(w, "654321");
    expect(api.find("POST", "/auth/mfa")[0]?.body).toEqual({ challenge_id: "challenge-example", code: "654321" });
    expect(useAuthStore().user?.username).toBe("admin-example");
    expect(router.currentRoute.value.fullPath).toBe("/users");
    w.unmount();
  });

  it("explains a wrong password and a refused code", async () => {
    mockApi({
      "POST /auth/login": [
        { status: 401, body: { detail: "invalid_credentials" } },
        { body: { challenge_id: "challenge-example", purpose: "login" } },
      ],
      "POST /auth/mfa": { status: 401, body: { detail: "invalid_code" } },
    });
    const { wrapper: w } = await mountApp(LoginView, { path: "/login" });
    await signInWithPassword(w, "wrong-fake-password");
    expect(w.get('[data-testid="login-error"]').text()).toContain("Username or password is not correct");
    expect((w.get('[data-testid="login-password"]').element as HTMLInputElement).value).toBe("");

    await signInWithPassword(w);
    await enterCode(w, "000000");
    expect(w.get('[data-testid="login-error"]').text()).toContain("The code was not accepted");
    expect(heading(w)).toBe("Two-factor code");
    w.unmount();
  });

  it("accepts a recovery code instead of the app code", async () => {
    const api = mockApi({
      "POST /auth/login": { body: { challenge_id: "challenge-example", purpose: "login" } },
      "POST /auth/mfa": { body: { user: ADMIN } },
    });
    const { wrapper: w } = await mountApp(LoginView, { path: "/login" });
    await signInWithPassword(w);
    await w.get('[data-testid="toggle-recovery"]').trigger("click");
    expect(w.find('[data-testid="recovery-input"]').exists()).toBe(true);
    await enterCode(w, "FAKE-RECOVERY-1");
    expect(api.find("POST", "/auth/mfa")[0]?.body).toEqual({ challenge_id: "challenge-example", code: "FAKE-RECOVERY-1" });
    expect(useAuthStore().user?.id).toBe(ADMIN.id);
    w.unmount();
  });

  it("enrols two-factor at first sign-in with QR code and key text", async () => {
    const api = mockApi({
      "POST /auth/login": { body: { challenge_id: "challenge-example", purpose: "enrol", otpauth: OTPAUTH } },
      "POST /auth/mfa": { body: { user: ADMIN, recovery_codes: ["FAKE-AAAA-0001", "FAKE-AAAA-0002"] } },
    });
    const { wrapper: w, router } = await mountApp(LoginView, { path: "/login" });
    await signInWithPassword(w);
    expect(heading(w)).toBe("Set up two-factor sign-in");
    expect(w.get('[data-testid="qr-code"]').attributes("alt")).toContain("QR code");
    expect(w.get('[data-testid="totp-secret"]').text()).toBe("JBSW Y3DP EHPK 3PXP");
    expect(w.find('[data-testid="toggle-recovery"]').exists()).toBe(false);

    await w.get('[data-testid="totp-input"]').setValue("246810");
    await w.get("form").trigger("submit");
    await flushPromises();
    expect(api.find("POST", "/auth/mfa")[0]?.body).toEqual({ challenge_id: "challenge-example", code: "246810" });

    // Recovery codes are shown once before entering the app.
    expect(heading(w)).toBe("Save your recovery codes");
    expect(w.text()).toContain("FAKE-AAAA-0002");
    expect(router.currentRoute.value.name).toBe("login");
    await w.get('[data-testid="recovery-ack"]').setValue(true);
    await w.get('[data-testid="recovery-continue"]').trigger("click");
    await flushPromises();
    expect(router.currentRoute.value.fullPath).toBe("/");
    w.unmount();
  });

  it("asks to wait when the central limits sign-in attempts", async () => {
    mockApi({ "POST /auth/login": { status: 429, body: { detail: "too many failed sign-ins from this address" } } });
    const { wrapper: w } = await mountApp(LoginView, { path: "/login" });
    await signInWithPassword(w);
    expect(w.get('[data-testid="login-error"]').text()).toContain("Too many sign-in attempts right now");
    w.unmount();
  });

  it("restarts from the password when the challenge expired", async () => {
    mockApi({
      "POST /auth/login": { body: { challenge_id: "challenge-example", purpose: "login" } },
      "POST /auth/mfa": { status: 410 },
    });
    const { wrapper: w } = await mountApp(LoginView, { path: "/login" });
    await signInWithPassword(w);
    await enterCode(w, "111111");
    expect(heading(w)).toBe("Sign in to Ferryway");
    expect(w.text()).toContain("The sign-in attempt has expired");
    w.unmount();
  });

  it("restarts from the password when the account got locked during the code step", async () => {
    mockApi({
      "POST /auth/login": { body: { challenge_id: "challenge-example", purpose: "login" } },
      "POST /auth/mfa": { status: 423, body: { detail: "too many failed attempts" } },
    });
    const { wrapper: w } = await mountApp(LoginView, { path: "/login" });
    await signInWithPassword(w);
    await enterCode(w, "111111");
    expect(heading(w)).toBe("Sign in to Ferryway");
    expect(w.text()).toContain("Too many failed attempts");
    w.unmount();
  });
});
