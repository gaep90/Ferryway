import { createPinia, setActivePinia } from "pinia";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createMemoryHistory } from "vue-router";
import { createAppRouter } from "@/router";
import { ADMIN, mockApi, OBSERVER } from "./helpers";

beforeEach(() => setActivePinia(createPinia()));
afterEach(() => vi.unstubAllGlobals());

async function navigate(path: string) {
  const router = createAppRouter(createMemoryHistory());
  await router.push(path);
  return router.currentRoute.value;
}

describe("router guards", () => {
  it("sends every page to the wizard while in setup mode", async () => {
    mockApi({ "GET /setup/status": { body: { mode: "setup", step: "admin" } } });
    expect((await navigate("/users")).name).toBe("setup");
  });

  it("closes the wizard once the central is ready", async () => {
    mockApi({ "GET /setup/status": { body: { mode: "ready" } } });
    expect((await navigate("/setup")).name).toBe("login");
  });

  it("asks to sign in, keeping the requested page", async () => {
    mockApi({ "GET /setup/status": { body: { mode: "ready" } }, "GET /auth/me": { status: 401 } });
    const route = await navigate("/users");
    expect(route.name).toBe("login");
    expect(route.query.redirect).toBe("/users");
  });

  it("lets an administrator open the audit log", async () => {
    mockApi({ "GET /setup/status": { body: { mode: "ready" } }, "GET /auth/me": { body: ADMIN } });
    expect((await navigate("/audit")).name).toBe("audit");
  });

  it("shows observers why the administrators' pages are closed", async () => {
    mockApi({ "GET /setup/status": { body: { mode: "ready" } }, "GET /auth/me": { body: OBSERVER } });
    expect((await navigate("/audit")).name).toBe("forbidden");
    expect((await navigate("/stacks/0190a0b2-0000-7000-8000-0000000000c1/restore")).name).toBe("forbidden");
  });

  it("does not show the observer explanation to administrators", async () => {
    mockApi({ "GET /setup/status": { body: { mode: "ready" } }, "GET /auth/me": { body: ADMIN } });
    expect((await navigate("/forbidden")).name).toBe("overview");
  });

  it("lets observers read the nodes page", async () => {
    mockApi({ "GET /setup/status": { body: { mode: "ready" } }, "GET /auth/me": { body: OBSERVER } });
    expect((await navigate("/nodes")).name).toBe("nodes");
  });

  it("lets observers read the stacks list and a stack page", async () => {
    mockApi({ "GET /setup/status": { body: { mode: "ready" } }, "GET /auth/me": { body: OBSERVER } });
    expect((await navigate("/stacks")).name).toBe("stacks");
    expect((await navigate("/stacks/0190a0b2-0000-7000-8000-0000000000c1")).name).toBe("stack");
  });
});
