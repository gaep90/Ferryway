import { useAuthStore } from "@/stores/auth";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { vi } from "vitest";
import { defineComponent, h, type Component } from "vue";
import { createMemoryHistory, createRouter } from "vue-router";
import { createAppI18n, type Locale } from "@/i18n";
import { initialPrefs } from "@/lib/overview";
import { routes } from "@/router";

export interface Call {
  method: string;
  path: string;
  query: URLSearchParams;
  headers: Record<string, string>;
  body: unknown;
}

export interface Reply {
  status?: number;
  body?: unknown;
  headers?: Record<string, string>;
}

type Handler = Reply | ((call: Call) => Reply);

/**
 * Replaces global fetch with a route table keyed by "METHOD /path" (path without /api/v1).
 * Unknown routes answer 404. Every call is recorded.
 */
export function mockApi(table: Record<string, Handler | Handler[]>) {
  const calls: Call[] = [];
  const queues = new Map<string, Handler[]>();
  for (const [k, v] of Object.entries(table)) queues.set(k, Array.isArray(v) ? [...v] : [v]);

  const fetchMock = vi.fn(async (input: RequestInfo | URL, init: RequestInit = {}) => {
    const url = new URL(String(input), "http://ferryway.example.test");
    const path = url.pathname.replace(/^\/api\/v1/, "");
    const headers: Record<string, string> = {};
    new Headers(init.headers).forEach((value, key) => (headers[key] = value));
    const call: Call = {
      method: (init.method ?? "GET").toUpperCase(),
      path,
      query: url.searchParams,
      headers,
      body: typeof init.body === "string" ? JSON.parse(init.body) : undefined,
    };
    calls.push(call);
    const queue = queues.get(`${call.method} ${path}`);
    // The last handler of a list is reused for further calls.
    const handler = queue && (queue.length > 1 ? queue.shift() : queue[0]);
    const reply = handler === undefined ? { status: 404 } : typeof handler === "function" ? handler(call) : handler;
    const status = reply.status ?? 200;
    const body = status === 204 || reply.body === undefined ? null : JSON.stringify(reply.body);
    return new Response(body, { status, headers: { "Content-Type": "application/json", ...reply.headers } });
  });
  vi.stubGlobal("fetch", fetchMock);
  return { calls, fetchMock, find: (method: string, path: string) => calls.filter((c) => c.method === method && c.path === path) };
}

/** Renders teleported content (dialogs) in place, so the wrapper can find it. */
export const InlineTeleport = defineComponent({
  name: "InlineTeleport",
  setup(_, { slots }) {
    return () => h("div", { "data-teleport": "" }, slots.default?.());
  },
});

export async function mountApp(component: Component, opts: { locale?: Locale; path?: string; props?: Record<string, unknown>; user?: Parameters<ReturnType<typeof useAuthStore>["setUser"]>[0] } = {}) {
  const pinia = createPinia();
  setActivePinia(pinia);
  if (opts.user) useAuthStore().setUser(opts.user);
  const router = createRouter({ history: createMemoryHistory(), routes });
  await router.push(opts.path ?? "/");
  await router.isReady();
  const wrapper = mount(component, {
    props: opts.props,
    attachTo: document.body,
    global: { plugins: [pinia, router, createAppI18n(opts.locale ?? "en")], stubs: { teleport: InlineTeleport } },
  });
  await flushPromises();
  return { wrapper, router, pinia };
}

export const ADMIN = {
  id: "0190a0b2-0000-7000-8000-000000000001",
  username: "admin-example",
  role: "admin" as const,
  language: "en" as const,
  disabled: false,
  created_at: "2026-01-02T03:04:05Z",
  mfa_enrolled: true,
  overview: initialPrefs(),
};

/** How the central refuses a missing, wrong or replayed step-up code. */
export const STEP_UP_REFUSED: Reply = {
  status: 403,
  headers: { "X-Ferryway-Step-Up": "required" },
  body: { detail: "wrong or already used code; wait for the next code from your authenticator app" },
};

export const OBSERVER = {
  id: "0190a0b2-0000-7000-8000-000000000002",
  username: "observer-example",
  role: "observer" as const,
  language: "it" as const,
  disabled: true,
  created_at: "2026-01-03T03:04:05Z",
  mfa_enrolled: false,
  overview: initialPrefs(),
};
