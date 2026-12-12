import { flushPromises } from "@vue/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import AuditView from "@/views/AuditView.vue";
import { mockApi, mountApp } from "./helpers";

afterEach(() => vi.unstubAllGlobals());

const entry = (i: number, outcome: "success" | "failure" | "denied" = "success") => ({
  id: `entry-${i}`,
  at: "2026-02-03T04:05:06Z",
  actor: i === 0 ? "system" : "user-id",
  actor_name: i === 0 ? null : "admin-example",
  action: "user.create",
  target: "observer-example",
  ip: "192.0.2.10",
  outcome,
  detail: { role: "observer" },
});

describe("audit page", () => {
  it("filters, paginates and exports", async () => {
    const api = mockApi({
      "GET /audit": (call) => ({
        body: {
          items: [entry(0), entry(1, "denied")],
          total: call.query.get("outcome") ? 2 : 120,
        },
      }),
      "GET /audit/export": { body: [] },
    });
    vi.stubGlobal("URL", Object.assign(URL, { createObjectURL: vi.fn(() => "blob:fake"), revokeObjectURL: vi.fn() }));
    const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
    const { wrapper: w } = await mountApp(AuditView, { path: "/audit" });

    expect(api.find("GET", "/audit")[0]?.query.get("limit")).toBe("50");
    expect(w.text()).toContain("System");
    expect(w.text()).toContain("Denied");
    expect(w.text()).toContain("Page 1 of 3");
    // The marker and "Show" stay on one line in the narrow last column.
    expect(w.get("summary").classes()).toContain("whitespace-nowrap");

    await w.get('[data-testid="audit-next"]').trigger("click");
    await flushPromises();
    expect(api.find("GET", "/audit")[1]?.query.get("offset")).toBe("50");

    await w.get("select").setValue("denied");
    await w.findAll("input")[0]!.setValue("admin-example");
    await w.get("form").trigger("submit");
    await flushPromises();
    const filtered = api.find("GET", "/audit")[2]!;
    expect(filtered.query.get("outcome")).toBe("denied");
    expect(filtered.query.get("actor")).toBe("admin-example");
    expect(filtered.query.get("offset")).toBe("0");

    await w.get('[data-testid="export-csv"]').trigger("click");
    await flushPromises();
    const exp = api.find("GET", "/audit/export")[0]!;
    expect(exp.query.get("format")).toBe("csv");
    expect(exp.query.get("outcome")).toBe("denied");
    expect(click).toHaveBeenCalledTimes(1);
    click.mockRestore();
    w.unmount();
  });

  it("rejects a start date after the end date", async () => {
    mockApi({ "GET /audit": { body: { items: [], total: 0 } } });
    const { wrapper: w } = await mountApp(AuditView, { path: "/audit" });
    const dates = w.findAll('input[type="date"]');
    await dates[0]!.setValue("2026-03-02");
    await dates[1]!.setValue("2026-03-01");
    await w.get("form").trigger("submit");
    expect(w.text()).toContain("The start date is after the end date");
    w.unmount();
  });
});
