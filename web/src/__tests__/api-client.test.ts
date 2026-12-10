import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiError, NetworkError, request, setUnauthorizedHandler, StepUpError } from "@/api/client";
import { errorKey } from "@/lib/errors";
import { mockApi, STEP_UP_REFUSED } from "./helpers";

afterEach(() => {
  vi.unstubAllGlobals();
  setUnauthorizedHandler(null);
});

describe("API client", () => {
  it("adds the CSRF header, JSON body and optional setup/step-up headers", async () => {
    const api = mockApi({ "POST /users": { status: 201, body: { ok: true } } });
    await request("POST", "/users", { body: { a: 1 }, totp: "123456", setupCode: "TEST-CODE" });
    const [call] = api.calls;
    expect(call?.headers).toMatchObject({
      "x-requested-with": "ferryway",
      "content-type": "application/json",
      "x-ferryway-totp": "123456",
      "x-setup-code": "TEST-CODE",
    });
    expect(call?.body).toEqual({ a: 1 });
  });

  it("omits the optional headers when not needed", async () => {
    const api = mockApi({ "GET /users": { body: [] } });
    await request("GET", "/users");
    expect(api.calls[0]?.headers["x-requested-with"]).toBe("ferryway");
    expect(api.calls[0]?.headers["x-ferryway-totp"]).toBeUndefined();
    expect(api.calls[0]?.headers["x-setup-code"]).toBeUndefined();
    expect(api.calls[0]?.headers["x-ferryway-background"]).toBeUndefined();
  });

  it("marks automatic refreshes so they do not extend the session", async () => {
    const api = mockApi({ "GET /nodes": { body: [] } });
    await request("GET", "/nodes", { background: true });
    expect(api.calls[0]?.headers["x-ferryway-background"]).toBe("1");
  });

  it("calls the unauthorized handler on 401, unless the caller handles it", async () => {
    mockApi({ "GET /users": { status: 401 }, "POST /auth/login": { status: 401 } });
    const handler = vi.fn();
    setUnauthorizedHandler(handler);
    await expect(request("GET", "/users")).rejects.toBeInstanceOf(ApiError);
    expect(handler).toHaveBeenCalledTimes(1);
    await expect(request("POST", "/auth/login", { allowUnauthorized: true })).rejects.toMatchObject({ status: 401 });
    expect(handler).toHaveBeenCalledTimes(1);
  });

  it("tells a refused step-up code from an ended session", async () => {
    const handler = vi.fn();
    setUnauthorizedHandler(handler);
    mockApi({ "PATCH /users/x": STEP_UP_REFUSED });
    const refused = await request("PATCH", "/users/x", { totp: "000000" }).catch((e: unknown) => e);
    expect(refused).toBeInstanceOf(StepUpError);
    expect(errorKey(refused)).toBe("errors.stepUpRejected");
    expect(handler).not.toHaveBeenCalled();

    vi.unstubAllGlobals();
    mockApi({ "PATCH /users/x": { status: 401, body: { detail: "not logged in or session expired" } } });
    const ended = await request("PATCH", "/users/x", { totp: "000000" }).catch((e: unknown) => e);
    expect(ended).not.toBeInstanceOf(StepUpError);
    expect(handler).toHaveBeenCalledTimes(1);

    vi.unstubAllGlobals();
    mockApi({ "PATCH /users/x": { status: 403, body: { detail: "this action requires the admin role" } } });
    const forbidden = await request("PATCH", "/users/x", { totp: "000000" }).catch((e: unknown) => e);
    expect(forbidden).not.toBeInstanceOf(StepUpError);
    expect(errorKey(forbidden)).toBe("errors.forbidden");
  });

  it("keeps only machine codes from error bodies", async () => {
    mockApi({
      "GET /a": { status: 409, body: { detail: "username_taken" } },
      "GET /b": { status: 400, body: { detail: "Some free text from the server" } },
    });
    expect(await request("GET", "/a").catch((e: ApiError) => e.code)).toBe("username_taken");
    expect(await request("GET", "/b").catch((e: ApiError) => e.code)).toBeNull();
  });

  it("prefers the code field and maps each code to its own message", async () => {
    mockApi({
      "POST /users": { status: 422, body: { detail: "the username must be ...", code: "username_invalid" } },
      "POST /auth/me/password": { status: 422, body: { detail: "the current password is wrong", code: "current_password_wrong" } },
      "PATCH /users/x": { ...STEP_UP_REFUSED, body: { detail: "locked", code: "account_locked" } },
    });
    const invalid = await request("POST", "/users").catch((e: unknown) => e);
    expect((invalid as ApiError).code).toBe("username_invalid");
    expect(errorKey(invalid, "createUser")).toBe("errors.usernameFormat");
    const wrong = await request("POST", "/auth/me/password").catch((e: unknown) => e);
    expect(errorKey(wrong, "stepUp")).toBe("errors.currentPasswordWrong");
    const locked = await request("PATCH", "/users/x", { totp: "000000" }).catch((e: unknown) => e);
    expect(locked).toBeInstanceOf(StepUpError);
    expect(errorKey(locked)).toBe("errors.stepUpLocked");
    // Unknown codes fall back to the status.
    expect(errorKey(new ApiError(409, "something_new"), "createUser")).toBe("errors.usernameTaken");
  });

  it("reports an unreachable server as a network error", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new TypeError("Failed to fetch")));
    const err = await request("GET", "/users").catch((e: unknown) => e);
    expect(err).toBeInstanceOf(NetworkError);
    expect(errorKey(err)).toBe("errors.network");
  });
});
