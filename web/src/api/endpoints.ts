import { request, send } from "./client";
import type {
  AuditEntry,
  AuditFilters,
  AuditPage,
  Language,
  LoginResponse,
  MasterKeyResponse,
  MfaResponse,
  NewUser,
  NodeDeleteResponse,
  NodeEnrollment,
  NodeInfo,
  RecoveryCodesResponse,
  SetupAdminResponse,
  SetupGlobals,
  SetupStatus,
  User,
  UserPatch,
} from "./types";

const setupOpts = (code: string) => ({ setupCode: code, allowUnauthorized: true });

export const setupApi = {
  status: () => request<SetupStatus>("GET", "/setup/status", { allowUnauthorized: true }),
  createAdmin: (code: string, username: string, password: string) =>
    request<SetupAdminResponse>("POST", "/setup/admin", { ...setupOpts(code), body: { username, password } }),
  confirmTotp: (code: string, totp: string) =>
    request<RecoveryCodesResponse>("POST", "/setup/admin/totp", { ...setupOpts(code), body: { code: totp } }),
  createMasterKey: (code: string) => request<MasterKeyResponse>("POST", "/setup/master-key", setupOpts(code)),
  confirmMasterKey: (code: string, groups: Record<string, string>) =>
    request<unknown>("POST", "/setup/master-key/confirm", { ...setupOpts(code), body: { groups } }),
  saveGlobals: (code: string, globals: SetupGlobals) =>
    request<unknown>("POST", "/setup/globals", { ...setupOpts(code), body: globals }),
  finish: (code: string) => request<unknown>("POST", "/setup/finish", setupOpts(code)),
};

/** Accepts both `{user, recovery_codes?}` and a bare user object. */
function toMfaResponse(data: MfaResponse | User): MfaResponse {
  return "user" in data ? data : { user: data };
}

export const authApi = {
  login: (username: string, password: string) =>
    request<LoginResponse>("POST", "/auth/login", { body: { username, password }, allowUnauthorized: true }),
  mfa: async (challengeId: string, code: string) =>
    toMfaResponse(
      await request<MfaResponse | User>("POST", "/auth/mfa", {
        body: { challenge_id: challengeId, code },
        allowUnauthorized: true,
      }),
    ),
  me: () => request<User>("GET", "/auth/me", { allowUnauthorized: true }),
  updateMe: (language: Language) => request<User | undefined>("PATCH", "/auth/me", { body: { language } }),
  changePassword: (current: string, next: string, totp: string) =>
    request<unknown>("POST", "/auth/me/password", { body: { current, new: next }, totp }),
  logout: () => request<unknown>("POST", "/auth/logout", { allowUnauthorized: true }),
};

export const usersApi = {
  list: async () => {
    const data = await request<User[] | { items: User[] }>("GET", "/users");
    return Array.isArray(data) ? data : data.items;
  },
  create: (user: NewUser, totp: string) => request<User>("POST", "/users", { body: user, totp }),
  update: (id: string, patch: UserPatch, totp: string) =>
    request<User>("PATCH", `/users/${encodeURIComponent(id)}`, { body: patch, totp }),
  resetTotp: (id: string, totp: string) =>
    request<unknown>("POST", `/users/${encodeURIComponent(id)}/reset-2fa`, { totp }),
};

export const AUDIT_PAGE_SIZE = 50;

function auditQuery(filters: AuditFilters) {
  return {
    actor: filters.actor?.trim(),
    action: filters.action?.trim(),
    outcome: filters.outcome,
    from: filters.from,
    to: filters.to,
  };
}

export const auditApi = {
  list: async (filters: AuditFilters, page: number): Promise<AuditPage> => {
    const data = await request<AuditEntry[] | { items: AuditEntry[]; total?: number }>("GET", "/audit", {
      query: { ...auditQuery(filters), limit: AUDIT_PAGE_SIZE, offset: (page - 1) * AUDIT_PAGE_SIZE },
    });
    if (Array.isArray(data)) return { items: data, total: null };
    return { items: data.items, total: typeof data.total === "number" ? data.total : null };
  },
  export: async (filters: AuditFilters, format: "csv" | "json") => {
    const res = await send("GET", "/audit/export", { query: { ...auditQuery(filters), format } });
    return res.blob();
  },
};

export const nodesApi = {
  /** `background`: an automatic refresh, which does not extend the session. */
  list: async (opts: { background?: boolean } = {}) => {
    const data = await request<NodeInfo[] | { items: NodeInfo[] }>("GET", "/nodes", {
      background: opts.background,
    });
    return Array.isArray(data) ? data : data.items;
  },
  /** One-time registration command (admin, step-up). The answer holds a secret token: callers
   * keep it in component state only and drop it when the dialog closes. */
  enroll: (name: string, totp: string) =>
    request<NodeEnrollment>("POST", "/nodes/enrollment", { body: { name }, totp }),
  /** `name` is the node name typed by the user as confirmation. */
  /** Returns the command that removes the agent from the node, when the central sends one. */
  revoke: async (id: string, name: string, totp: string): Promise<string | null> => {
    const data = await request<{ removal_command?: string } | undefined>(
      "POST",
      `/nodes/${encodeURIComponent(id)}/revoke`,
      { body: { name }, totp },
    );
    return data?.removal_command ?? null;
  },
  remove: async (id: string, name: string, totp: string): Promise<string | null> => {
    const data = await request<NodeDeleteResponse | undefined>("DELETE", `/nodes/${encodeURIComponent(id)}`, {
      body: { name },
      totp,
    });
    return data?.removal_command ?? null;
  },
};
