import { flushPromises, type VueWrapper } from "@vue/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import { useAuthStore } from "@/stores/auth";
import UsersView from "@/views/UsersView.vue";
import { ADMIN, mockApi, mountApp, OBSERVER, STEP_UP_REFUSED } from "./helpers";

afterEach(() => vi.unstubAllGlobals());

async function mountAs(user: typeof ADMIN | typeof OBSERVER, locale: "en" | "it" = "en") {
  const ctx = await mountApp(UsersView, { path: "/users", locale });
  useAuthStore().setUser(user);
  await flushPromises();
  return ctx;
}

async function confirmStepUp(w: VueWrapper, code: string) {
  await w.get('[data-testid="totp-input"]').setValue(code);
  await w.get('[data-testid="stepup-submit"]').element.closest("form")!.dispatchEvent(new Event("submit"));
  await flushPromises();
}

describe("users page", () => {
  it("renders the list in Italian, with state as text and icon", async () => {
    mockApi({ "GET /users": { body: [ADMIN, OBSERVER] } });
    const { wrapper: w } = await mountAs(ADMIN, "it");
    expect(w.text()).toContain("Utenti");
    const head = w.get("thead").text();
    for (const label of ["Nome utente", "Ruolo", "Due fattori", "Stato", "Creato"]) expect(head).toContain(label);
    const adminRow = w.get('[data-testid="user-row-admin-example"]');
    expect(adminRow.text()).toContain("Amministratore");
    expect(adminRow.text()).toContain("(tu)");
    expect(adminRow.text()).toContain("Il tuo account non si modifica da qui.");
    const observerRow = w.get('[data-testid="user-row-observer-example"]');
    expect(observerRow.text()).toContain("Osservatore");
    expect(observerRow.text()).toContain("Disattivato");
    expect(observerRow.text()).toContain("Al primo accesso");
    expect(observerRow.text()).toContain("Riattiva");
    expect(observerRow.text()).toContain("Azzera due fattori");
    // Each status badge carries an icon next to its text.
    expect(observerRow.findAll("span.rounded-full svg").length).toBeGreaterThanOrEqual(3);
    w.unmount();
  });

  it("hides the actions from observers", async () => {
    mockApi({ "GET /users": { body: { items: [ADMIN, OBSERVER] } } });
    const { wrapper: w } = await mountAs(OBSERVER);
    expect(w.find('[data-testid="user-new"]').exists()).toBe(false);
    expect(w.find('[data-testid="toggle-admin-example"]').exists()).toBe(false);
    expect(w.text()).toContain("Only administrators can change them.");
    w.unmount();
  });

  it("disables a user after a step-up code", async () => {
    const api = mockApi({
      "GET /users": [{ body: [ADMIN, { ...OBSERVER, disabled: false }] }, { body: [ADMIN, OBSERVER] }],
      "PATCH /users/0190a0b2-0000-7000-8000-000000000002": { body: OBSERVER },
    });
    const { wrapper: w } = await mountAs(ADMIN);
    await w.get('[data-testid="toggle-observer-example"]').trigger("click");
    await flushPromises();
    expect(w.get('[data-testid="stepup-summary"]').text()).toContain("Disable observer-example");

    await w.get('[data-testid="totp-input"]').setValue("12");
    await w.get('[data-testid="totp-input"]').element.closest("form")!.dispatchEvent(new Event("submit"));
    await flushPromises();
    expect(w.text()).toContain("Enter the 6 digits");

    await confirmStepUp(w, "135790");
    const [patch] = api.find("PATCH", "/users/0190a0b2-0000-7000-8000-000000000002");
    expect(patch?.headers["x-ferryway-totp"]).toBe("135790");
    expect(patch?.headers["x-requested-with"]).toBe("ferryway");
    expect(patch?.body).toEqual({ disabled: true });
    expect(w.get('[data-testid="users-success"]').text()).toContain("observer-example is disabled");
    expect(w.find('[data-testid="stepup-summary"]').exists()).toBe(false);
    w.unmount();
  });

  it("keeps the step-up dialog open with an explanation when the code is refused", async () => {
    const api = mockApi({
      "GET /users": { body: [ADMIN, OBSERVER] },
      "GET /auth/me": { body: ADMIN },
      "POST /users/0190a0b2-0000-7000-8000-000000000002/reset-2fa": STEP_UP_REFUSED,
    });
    const { wrapper: w, router } = await mountAs(ADMIN);
    await w.get('[data-testid="reset-observer-example"]').trigger("click");
    await flushPromises();
    await confirmStepUp(w, "111111");
    expect(api.find("POST", "/users/0190a0b2-0000-7000-8000-000000000002/reset-2fa")).toHaveLength(1);
    expect(w.find('[data-testid="stepup-summary"]').exists()).toBe(true);
    expect(w.text()).toContain("The code was not accepted");
    expect(router.currentRoute.value.name).toBe("users");
    w.unmount();
  });

  it("creates a user: form, then step-up, then the request", async () => {
    const api = mockApi({
      "GET /users": { body: [ADMIN] },
      "POST /users": { status: 201, body: OBSERVER },
    });
    const { wrapper: w } = await mountAs(ADMIN);
    await w.get('[data-testid="user-new"]').trigger("click");
    await flushPromises();
    await w.get('[data-testid="new-username"]').setValue("observer-example");
    await w.get('[data-testid="new-password"]').setValue("fake-temporary-password");
    await w.get('[data-testid="new-submit"]').element.closest("form")!.dispatchEvent(new Event("submit"));
    await flushPromises();
    expect(api.find("POST", "/users")).toHaveLength(0);
    expect(w.get('[data-testid="stepup-summary"]').text()).toContain("Create the user observer-example with the role Observer");

    await confirmStepUp(w, "222222");
    const [create] = api.find("POST", "/users");
    expect(create?.headers["x-ferryway-totp"]).toBe("222222");
    expect(create?.body).toEqual({
      username: "observer-example",
      password: "fake-temporary-password",
      role: "observer",
      language: "en",
    });
    expect(w.get('[data-testid="users-success"]').text()).toContain("User observer-example created");
    w.unmount();
  });

  it("checks the username format before asking for a code", async () => {
    const api = mockApi({ "GET /users": { body: [ADMIN] } });
    const { wrapper: w } = await mountAs(ADMIN);
    await w.get('[data-testid="user-new"]').trigger("click");
    await flushPromises();
    await w.get('[data-testid="new-username"]').setValue("José Example");
    await w.get('[data-testid="new-password"]').setValue("fake-temporary-password");
    await w.get('[data-testid="new-submit"]').element.closest("form")!.dispatchEvent(new Event("submit"));
    await flushPromises();
    expect(w.text()).toContain("Spaces are not allowed");
    expect(w.find('[data-testid="stepup-summary"]').exists()).toBe(false);
    expect(api.find("POST", "/users")).toHaveLength(0);
    w.unmount();
  });

  it("explains a refused change by its code", async () => {
    mockApi({
      "GET /users": { body: [ADMIN, OBSERVER] },
      "PATCH /users/0190a0b2-0000-7000-8000-000000000002": {
        status: 409,
        body: { detail: "at least one enabled admin must remain", code: "last_admin" },
      },
    });
    const { wrapper: w } = await mountAs(ADMIN);
    await w.get('[data-testid="toggle-observer-example"]').trigger("click");
    await flushPromises();
    await confirmStepUp(w, "444444");
    expect(w.text()).toContain("At least one enabled administrator must remain");
    w.unmount();
  });

  it("tells that the account is locked when the step-up code is refused for that", async () => {
    mockApi({
      "GET /users": { body: [ADMIN, OBSERVER] },
      "POST /users/0190a0b2-0000-7000-8000-000000000002/reset-2fa": {
        ...STEP_UP_REFUSED,
        body: { detail: "too many wrong codes", code: "account_locked" },
      },
    });
    const { wrapper: w } = await mountAs(ADMIN);
    await w.get('[data-testid="reset-observer-example"]').trigger("click");
    await flushPromises();
    await confirmStepUp(w, "555555");
    expect(w.text()).toContain("the account is locked for 5 minutes");
    w.unmount();
  });

  it("changes a role after a step-up code", async () => {
    const api = mockApi({
      "GET /users": { body: [ADMIN, OBSERVER] },
      "PATCH /users/0190a0b2-0000-7000-8000-000000000002": { body: { ...OBSERVER, role: "admin" } },
    });
    const { wrapper: w } = await mountAs(ADMIN);
    await w.get('[data-testid="role-observer-example"]').trigger("click");
    await flushPromises();
    await w.get('[data-testid="role-submit"]').element.closest("form")!.dispatchEvent(new Event("submit"));
    await flushPromises();
    expect(w.get('[data-testid="stepup-summary"]').text()).toContain("Change the role of observer-example to Administrator");
    await confirmStepUp(w, "333333");
    expect(api.find("PATCH", "/users/0190a0b2-0000-7000-8000-000000000002")[0]?.body).toEqual({ role: "admin" });
    w.unmount();
  });
});
