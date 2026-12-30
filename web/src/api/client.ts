// Thin fetch wrapper for the central API.
// - Every request carries `X-Requested-With: ferryway` (CSRF rule of the central).
// - Optional `X-Setup-Code` (first-install wizard) and `X-Ferryway-Totp` (step-up) headers.
// - `X-Ferryway-Background: 1` on automatic refreshes: the central does not count them as user
//   activity, so a page left open does not keep the session alive (30 minutes idle limit).
// - A 401 outside the login/setup flow calls the registered handler (sends the user to sign in).
// Error objects never carry request bodies or header values, so secrets cannot leak through them.

export const API_BASE = "/api/v1";

/** The central answered with an error status. */
export class ApiError extends Error {
  readonly status: number;
  /** Machine-readable error code from the response body, when there is one. */
  readonly code: string | null;
  constructor(status: number, code: string | null) {
    super(`HTTP ${status}${code ? ` ${code}` : ""}`);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
  }
}

/** The central could not be reached. */
export class NetworkError extends Error {
  constructor() {
    super("network error");
    this.name = "NetworkError";
  }
}

/** The step-up code sent with a sensitive request was refused; the session is still valid. */
export class StepUpError extends ApiError {
  constructor(status: number, code: string | null) {
    super(status, code);
    this.name = "StepUpError";
  }
}

type Query = Record<string, string | number | null | undefined | boolean>;

export interface RequestOptions {
  body?: unknown;
  query?: Query;
  setupCode?: string;
  totp?: string;
  /** Return 401 to the caller instead of redirecting to the sign-in page. */
  allowUnauthorized?: boolean;
  /** Automatic refresh, not a user action: does not extend the session. */
  background?: boolean;
}

/** Request header marking an automatic refresh (see `RequestOptions.background`). */
export const BACKGROUND_HEADER = "X-Ferryway-Background";

let unauthorizedHandler: (() => void) | null = null;

export function setUnauthorizedHandler(handler: (() => void) | null): void {
  unauthorizedHandler = handler;
}

export function buildUrl(path: string, query?: Query): string {
  let url = API_BASE + path;
  if (query) {
    const params = new URLSearchParams();
    for (const [key, value] of Object.entries(query)) {
      if (value !== undefined && value !== null && value !== "") params.set(key, String(value));
    }
    const qs = params.toString();
    if (qs) url += `?${qs}`;
  }
  return url;
}

const CODE_PATTERN = /^[a-z][a-z0-9_.-]{1,63}$/;

/** The central answers errors as `{"detail": "<text>", "code": "<machine code>"}`; older or
 * generic errors carry only `detail`. */
async function readErrorCode(res: Response): Promise<string | null> {
  try {
    const data = (await res.json()) as { detail?: unknown; code?: unknown } | null;
    const candidates = [data?.code, data?.detail];
    // Only short machine codes are kept; free text from the server is never shown to users.
    const raw = candidates.find((c): c is string => typeof c === "string" && CODE_PATTERN.test(c));
    return raw ?? null;
  } catch {
    return null;
  }
}

/** Response header the central sets when it refuses a step-up code (missing, wrong, replayed). */
export const STEP_UP_REQUIRED_HEADER = "X-Ferryway-Step-Up";

/** Performs a request and returns the raw successful response. */
export async function send(method: string, path: string, opts: RequestOptions = {}): Promise<Response> {
  const headers: Record<string, string> = {
    Accept: "application/json",
    "X-Requested-With": "ferryway",
  };
  if (opts.body !== undefined) headers["Content-Type"] = "application/json";
  if (opts.setupCode) headers["X-Setup-Code"] = opts.setupCode;
  if (opts.totp) headers["X-Ferryway-Totp"] = opts.totp;
  if (opts.background) headers[BACKGROUND_HEADER] = "1";

  let res: Response;
  try {
    res = await fetch(buildUrl(path, opts.query), {
      method,
      headers,
      body: opts.body === undefined ? undefined : JSON.stringify(opts.body),
      credentials: "same-origin",
      cache: "no-store",
    });
  } catch {
    throw new NetworkError();
  }
  if (res.ok) return res;

  const code = await readErrorCode(res);
  // The central answers 403 with this header when the step-up code is refused; the session is
  // still valid (an ended session answers 401).
  if (res.status === 403 && res.headers.get(STEP_UP_REQUIRED_HEADER) === "required") {
    throw new StepUpError(res.status, code);
  }
  if (res.status === 401 && !opts.allowUnauthorized) unauthorizedHandler?.();
  throw new ApiError(res.status, code);
}

/** Performs a request and decodes the JSON body (undefined for an empty body). */
export async function request<T>(method: string, path: string, opts: RequestOptions = {}): Promise<T> {
  const res = await send(method, path, opts);
  if (res.status === 204) return undefined as T;
  const text = await res.text();
  return (text ? JSON.parse(text) : undefined) as T;
}
