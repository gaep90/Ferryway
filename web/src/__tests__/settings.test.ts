import { flushPromises } from "@vue/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import { useAuthStore } from "@/stores/auth";
import PreferencesView from "@/views/PreferencesView.vue";
import SecurityView from "@/views/SecurityView.vue";
import { ADMIN, mockApi, mountApp } from "./helpers";

afterEach(() => vi.unstubAllGlobals());

describe("the pages of the signed-in user", () => {
  it("saves the language on the account and switches the interface", async () => {
    const api = mockApi({ "PATCH /auth/me": { body: { ...ADMIN, language: "it" } } });
    const { wrapper: w } = await mountApp(PreferencesView, { path: "/account" });
    useAuthStore().setUser(ADMIN);
    await w.get('input[value="it"]').setValue(true);
    await w.get('[data-testid="language-save"]').element.closest("form")!.dispatchEvent(new Event("submit"));
    await flushPromises();
    const [patch] = api.find("PATCH", "/auth/me");
    expect(patch?.body).toEqual({ language: "it" });
    expect(patch?.headers["x-requested-with"]).toBe("ferryway");
    expect(useAuthStore().user?.language).toBe("it");
    expect(w.text()).toContain("Lingua salvata.");
    expect(document.documentElement.lang).toBe("it");
    w.unmount();
  });

  it("says when the current password is wrong", async () => {
    mockApi({
      "POST /auth/me/password": {
        status: 422,
        body: { detail: "the current password is wrong", code: "current_password_wrong" },
      },
    });
    const { wrapper: w } = await mountApp(SecurityView, { path: "/account/security" });
    useAuthStore().setUser(ADMIN);
    await flushPromises();
    const inputs = w.findAll('input[type="password"]');
    expect(inputs).toHaveLength(3);
    await inputs[0]!.setValue("fake-wrong-current-pw");
    await inputs[1]!.setValue("fake-new-password-123");
    await inputs[2]!.setValue("fake-new-password-123");
    await inputs[0]!.element.closest("form")!.dispatchEvent(new Event("submit"));
    await flushPromises();
    await w.get('[data-testid="totp-input"]').setValue("246802");
    await w.get('[data-testid="stepup-submit"]').element.closest("form")!.dispatchEvent(new Event("submit"));
    await flushPromises();
    expect(w.text()).toContain("The current password is not correct");
    w.unmount();
  });
});
