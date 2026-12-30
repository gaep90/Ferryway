import { flushPromises } from "@vue/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import AppShell from "@/components/AppShell.vue";
import { useAuthStore } from "@/stores/auth";
import { ADMIN, mockApi, mountApp, OBSERVER } from "./helpers";

// Stage 11, owner decision of 11 Dec: the notice on every page while a central rebuilt from
// the catalog keeps rounds, backups and clean-up suspended, and its confirmation.

const HELD = { held: true, since: "2026-12-11T09:00:00+00:00", catalog_created_at: "2026-12-10T21:00:00+00:00" };
const FREE = { held: false, since: null, catalog_created_at: null };

async function mountShell(user: typeof ADMIN | typeof OBSERVER, locale: "en" | "it" = "en") {
  const mounted = await mountApp(AppShell, { locale });
  useAuthStore().setUser({ ...user, disabled: false });
  await flushPromises();
  return mounted;
}

afterEach(() => {
  vi.unstubAllGlobals();
  document.body.replaceChildren();
});

describe("recovery hold notice", () => {
  it("shows the hold to administrators and confirms it with a fresh code", async () => {
    const api = mockApi({
      "GET /alerts/summary": { body: { unread: 0, open: 0 } },
      "GET /recovery/hold": { body: HELD },
      "POST /recovery/hold/confirm": [
        { status: 403, body: { detail: "refused", code: "code_rejected" }, headers: { "X-Ferryway-Step-Up": "required" } },
        { body: FREE },
      ],
    });
    const { wrapper: w } = await mountShell(ADMIN);
    const notice = w.get('[data-testid="recovery-hold"]');
    expect(notice.text()).toContain("Schedules and clean-up suspended after a recovery");
    expect(notice.text()).toContain("Restores remain possible");
    expect(api.find("GET", "/recovery/hold")).toHaveLength(1);

    await notice.get('[data-testid="recovery-hold-confirm"]').trigger("click");
    await flushPromises();
    expect(w.get('[data-testid="stepup-summary"]').text()).toContain("switched off for good");
    for (const code of ["123456", "654321"]) {
      await w.get('[data-testid="totp-input"]').setValue(code);
      await w.get('[data-testid="stepup-submit"]').element.closest("form")!.dispatchEvent(new Event("submit"));
      await flushPromises();
    }
    const confirms = api.find("POST", "/recovery/hold/confirm");
    expect(confirms.map((c) => c.headers["x-ferryway-totp"])).toEqual(["123456", "654321"]);
    expect(w.find('[data-testid="recovery-hold"]').exists()).toBe(false);
    expect(w.get('[data-testid="recovery-hold-done"]').text()).toContain("run again");
  });

  it("is not asked for nor shown to observers", async () => {
    const api = mockApi({
      "GET /alerts/summary": { body: { unread: 0, open: 0 } },
      "GET /recovery/hold": { body: HELD },
    });
    const { wrapper: w } = await mountShell(OBSERVER);
    expect(api.find("GET", "/recovery/hold")).toHaveLength(0);
    expect(w.find('[data-testid="recovery-hold"]').exists()).toBe(false);
  });

  it("shows nothing when the central is not held, and speaks Italian", async () => {
    mockApi({ "GET /alerts/summary": { body: { unread: 0, open: 0 } }, "GET /recovery/hold": { body: FREE } });
    const { wrapper: w } = await mountShell(ADMIN);
    expect(w.find('[data-testid="recovery-hold"]').exists()).toBe(false);
    document.body.replaceChildren();
    mockApi({ "GET /alerts/summary": { body: { unread: 0, open: 0 } }, "GET /recovery/hold": { body: HELD } });
    const { wrapper: it } = await mountShell(ADMIN, "it");
    expect(it.get('[data-testid="recovery-hold"]').text()).toContain("Pianificazioni e pulizia sospese dopo un recupero");
    expect(it.get('[data-testid="recovery-hold-confirm"]').text()).toBe("Il vecchio centrale è spento");
  });
});
