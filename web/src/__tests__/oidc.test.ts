import { flushPromises } from "@vue/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import OidcLink from "@/components/settings/OidcLink.vue";
import OidcSettings from "@/components/settings/OidcSettings.vue";
import { browser, rememberReturn, takeReturn } from "@/lib/oidc";
import { useAuthStore } from "@/stores/auth";
import LoginView from "@/views/LoginView.vue";
import { ADMIN, mockApi, mountApp } from "./helpers";

const URL_OUT = "https://id.example.test/authorize?state=s";
const id = (name: string) => `[data-testid="${name}"]`;
type Table = Parameters<typeof mockApi>[0];
let went: string[] = [];

beforeEach(() => {
  went = [];
  vi.spyOn(browser, "go").mockImplementation((url) => void went.push(url));
});
afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

async function confirm() {
  const input = document.querySelector<HTMLInputElement>(id("totp-input"))!;
  input.value = "123456";
  input.dispatchEvent(new Event("input"));
  await flushPromises();
  input.closest("form")!.dispatchEvent(new Event("submit", { cancelable: true }));
  await flushPromises();
}

describe("sign-in page", () => {
  it("has the button only when the provider is on, and leaves for it", async () => {
    mockApi({ "GET /auth/methods": { body: { oidc: null } } } as Table);
    const off = await mountApp(LoginView, { path: "/login" });
    await flushPromises();
    expect(off.wrapper.find(id("login-oidc")).exists()).toBe(false);
    off.wrapper.unmount();

    mockApi({
      "GET /auth/methods": { body: { oidc: "Example ID" } },
      "POST /auth/oidc/start": { body: { url: URL_OUT } },
    } as Table);
    const { wrapper } = await mountApp(LoginView, { path: "/login?redirect=/stacks" });
    await flushPromises();
    expect(wrapper.get(id("login-oidc")).text()).toBe("Sign in with Example ID");
    await wrapper.get(id("login-oidc")).trigger("click");
    await flushPromises();
    expect(went).toEqual([URL_OUT]);
    expect(takeReturn()).toBe("/stacks");
    wrapper.unmount();
  });

  it("goes on with the code when the browser comes back", async () => {
    rememberReturn(null);
    const api = mockApi({
      "GET /auth/methods": { body: { oidc: "Example ID" } },
      "POST /auth/oidc/callback": { body: { purpose: "login", challenge_id: "ch-1", otpauth: null } },
    } as Table);
    const { wrapper, router } = await mountApp(LoginView, { path: "/login/oidc?code=abc&state=s" });
    await flushPromises();
    expect(api.calls.find((c) => c.method === "POST")?.body).toEqual({ code: "abc", state: "s" });
    expect(wrapper.find(id("totp-input")).exists()).toBe(true);
    expect(router.currentRoute.value.fullPath).toBe("/login/oidc"); // the code left the address
    wrapper.unmount();
  });

  it("explains an account nobody linked and keeps the password form", async () => {
    mockApi({
      "GET /auth/methods": { body: { oidc: "Example ID" } },
      "POST /auth/oidc/callback": { status: 401, body: { detail: "x", code: "oidc_not_linked" } },
    } as Table);
    const { wrapper } = await mountApp(LoginView, { path: "/login/oidc?code=abc&state=s" });
    await flushPromises();
    expect(wrapper.get(id("login-error")).text()).toContain("not linked to a Ferryway user");
    expect(wrapper.find(id("login-username")).exists()).toBe(true);
    wrapper.unmount();
  });
});

describe("settings", () => {
  it("links the user's own account with a code", async () => {
    mockApi({
      "GET /auth/methods": { body: { oidc: "Example ID" } },
      "POST /auth/me/oidc": { body: { url: URL_OUT } },
    } as Table);
    const { wrapper } = await mountApp(OidcLink, { path: "/account/security" });
    useAuthStore().setUser(ADMIN);
    await flushPromises();
    await wrapper.get(id("oidc-link-action")).trigger("click");
    await flushPromises();
    expect(went).toEqual([]);
    await confirm();
    expect(went).toEqual([URL_OUT]);
    wrapper.unmount();
  });

  it("offers no unlinking to a user without a password", async () => {
    mockApi({ "GET /auth/methods": { body: { oidc: "Example ID" } } } as Table);
    const { wrapper } = await mountApp(OidcLink, { path: "/account/security" });
    useAuthStore().setUser({ ...ADMIN, oidc_linked: true, has_password: false });
    await flushPromises();
    expect(wrapper.get(id("oidc-link")).text()).toContain("no password");
    expect(wrapper.find(id("oidc-link-action")).exists()).toBe(false);
    wrapper.unmount();
  });

  it("saves the provider and never shows its secret", async () => {
    const shown = { name: "Example ID", issuer: "https://id.example.test/", client_id: "ferryway", ca_pem: null, enabled: true, create_users: false };
    const api = mockApi({ "GET /settings/oidc": { body: null }, "PUT /settings/oidc": { body: shown } } as Table);
    const { wrapper } = await mountApp(OidcSettings);
    await flushPromises();
    await wrapper.get("form").trigger("submit");
    expect(document.querySelector(id("totp-input"))).toBeNull(); // empty fields
    await wrapper.get(id("oidc-name")).setValue("Example ID");
    await wrapper.get(id("oidc-issuer")).setValue("https://id.example.test/");
    await wrapper.get(id("oidc-client-id")).setValue("ferryway");
    await wrapper.get(id("oidc-client-secret")).setValue("test-only-secret");
    await wrapper.get(id("oidc-create-users")).trigger("click");
    await wrapper.get("form").trigger("submit");
    await flushPromises();
    await confirm();
    expect(api.calls.find((c) => c.method === "PUT")?.body).toEqual({ ...shown, client_secret: "test-only-secret" });
    expect(wrapper.get<HTMLInputElement>(id("oidc-client-secret")).element.value).toBe("");
    wrapper.unmount();
  });
});
