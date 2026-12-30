import { request, send } from "./client";
import type {
  ApiToken,
  OidcReturn,
  OidcSettings,
  TelemetryState,
  ActivityDetail,
  ActivityFilters,
  ActivityLogPage,
  ActivityPage,
  AuditEntry,
  AuditFilters,
  AuditPage,
  BackupCopy,
  BackupDowntime,
  BackupEstimate,
  BackupSettings,
  BackupStarted,
  CatalogCopyResult,
  CatalogCopyState,
  DefinitionContent,
  DefinitionDiff,
  DefinitionVersion,
  Language,
  LoginResponse,
  LogLevel,
  MasterKeyResponse,
  Me,
  MfaResponse,
  NewUser,
  NodeDeleteResponse,
  NodeDeleteResult,
  NodeDetail,
  NodeEnrollment,
  NodeInfo,
  NodeSettings,
  OperationInfo,
  OverviewPrefs,
  PortainerBackups,
  PortainerBackupSettings,
  PortainerRemovedBackups,
  PortainerCertificate,
  PortainerEnrollment,
  PublicAddressCheck,
  PortainerEnvironment,
  PortainerInstance,
  PortainerInstanceInput,
  PortainerTestResult,
  RecoveryCodesResponse,
  RecoveryHold,
  RecoveryReport,
  RestoreApplyResponse,
  RestoreCatalogInfo,
  RestoreDestination,
  SetupAdminResponse,
  SetupGlobals,
  SetupStatus,
  StackComponent,
  StackDetail,
  StackSummary,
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
  /** `replace`: a new key in place of the one that waits for its check. */
  createMasterKey: (code: string, replace = false) =>
    request<MasterKeyResponse>("POST", "/setup/master-key", { ...setupOpts(code), body: { replace } }),
  confirmMasterKey: (code: string, groups: Record<string, string>) =>
    request<unknown>("POST", "/setup/master-key/confirm", { ...setupOpts(code), body: { groups } }),
  saveGlobals: (code: string, globals: SetupGlobals) =>
    request<unknown>("POST", "/setup/globals", { ...setupOpts(code), body: globals }),
  finish: (code: string) => request<unknown>("POST", "/setup/finish", setupOpts(code)),
};

/** Accepts both `{user, recovery_codes?}` and a bare user object. */
function toMfaResponse(data: MfaResponse | Me): MfaResponse {
  return "user" in data ? data : { user: data };
}

export const authApi = {
  login: (username: string, password: string) =>
    request<LoginResponse>("POST", "/auth/login", { body: { username, password }, allowUnauthorized: true }),
  mfa: async (challengeId: string, code: string) =>
    toMfaResponse(
      await request<MfaResponse | Me>("POST", "/auth/mfa", {
        body: { challenge_id: challengeId, code },
        allowUnauthorized: true,
      }),
    ),
  me: () => request<Me>("GET", "/auth/me", { allowUnauthorized: true }),
  updateMe: (change: { language?: Language; overview?: OverviewPrefs }) =>
    request<Me | undefined>("PATCH", "/auth/me", { body: change }),
  changePassword: (current: string, next: string, totp: string) =>
    request<unknown>("POST", "/auth/me/password", { body: { current, new: next }, totp }),
  logout: () => request<unknown>("POST", "/auth/logout", { allowUnauthorized: true }),
};

export const telemetryApi = {
  read: () => request<TelemetryState>("GET", "/settings/telemetry"),
  save: (enabled: boolean, totp: string) =>
    request<TelemetryState>("PUT", "/settings/telemetry", { body: { enabled }, totp }),
};

export const oidcApi = {
  /** Name of the provider for the sign-in page; null when it is off. */
  provider: async () =>
    (await request<{ oidc: string | null }>("GET", "/auth/methods", { allowUnauthorized: true })).oidc,
  start: async () => (await request<{ url: string }>("POST", "/auth/oidc/start", { allowUnauthorized: true })).url,
  comeBack: (code: string, state: string) =>
    request<OidcReturn>("POST", "/auth/oidc/callback", { body: { code, state }, allowUnauthorized: true }),
  link: async (totp: string) => (await request<{ url: string }>("POST", "/auth/me/oidc", { totp })).url,
  unlink: (totp: string) => request<unknown>("DELETE", "/auth/me/oidc", { totp }),
  unlinkUser: (id: string, totp: string) =>
    request<unknown>("DELETE", `/users/${encodeURIComponent(id)}/oidc`, { totp }),
  settings: () => request<OidcSettings | null>("GET", "/settings/oidc"),
  save: (settings: OidcSettings & { client_secret: string | null }, totp: string) =>
    request<OidcSettings>("PUT", "/settings/oidc", { body: settings, totp }),
};

export const apiTokensApi = {
  list: () => request<ApiToken[]>("GET", "/api-tokens"),
  create: (token: { name: string; expires_in_days: number | null }, totp: string) =>
    request<ApiToken & { token: string }>("POST", "/api-tokens", { body: token, totp }),
  revoke: (id: string, totp: string) =>
    request<ApiToken>("POST", `/api-tokens/${encodeURIComponent(id)}/revoke`, { totp }),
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
  /** One node with its unattached volumes and networks and its inventory warnings. */
  get: (id: string) => request<NodeDetail>("GET", `/nodes/${encodeURIComponent(id)}`),
  updateAgent: (id: string) => request<{ operation_id: string }>("POST", `/nodes/${encodeURIComponent(id)}/update-agent`),
  settings: () => request<NodeSettings>("GET", "/settings/nodes"),
  saveSettings: (body: Partial<NodeSettings>, totp: string) =>
    request<NodeSettings>("PATCH", "/settings/nodes", { body, totp }),
  /** One-time registration command (admin, step-up). The answer holds a secret token: callers
   * keep it in component state only and drop it when the dialog closes. */
  enroll: (name: string, remote: boolean, totp: string) =>
    request<NodeEnrollment>("POST", "/nodes/enrollment", { body: { name, remote }, totp }),
  /** Saves the address of the nodes outside the network and tells who answers there. */
  publicAddress: (host: string, port: number) =>
    request<{ host: string; port: number; check: PublicAddressCheck }>("PUT", "/settings/nodes/public-address", { body: { host, port } }),
  uploadLimit: (id: string, megabits: number | null) =>
    request<NodeInfo>("PUT", `/nodes/${encodeURIComponent(id)}/upload-limit`, { body: { megabits } }),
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
  /** `throughPortainer`: also remove the agent container and its state volume through Portainer
   * (nodes linked to a Portainer environment). */
  remove: async (id: string, name: string, totp: string, throughPortainer = false): Promise<NodeDeleteResult> => {
    const data = await request<NodeDeleteResponse | undefined>("DELETE", `/nodes/${encodeURIComponent(id)}`, {
      body: throughPortainer ? { name, remove_through_portainer: true } : { name },
      totp,
    });
    return {
      command: data?.removal_command ?? null,
      portainerRemoved: typeof data?.portainer_removed === "boolean" ? data.portainer_removed : null,
      portainerError: data?.portainer_error ?? null,
      agentInUse: data?.agent_in_use === true,
    };
  },
  /** Installs the agent through Portainer (admin, step-up). The enrolment token stays on the
   * central: the answer holds no secret. */
  enrollPortainer: (body: { name: string; instance_id: string; endpoint_id: number; remote: boolean }, totp: string) =>
    request<PortainerEnrollment>("POST", "/nodes/enrollment/portainer", { body, totp }),
  /** Asks the agent for a fresh inventory (admin). */
  requestInventory: (id: string) =>
    request<{ operation_id: string }>("POST", `/nodes/${encodeURIComponent(id)}/inventory`),
};

/** Lists answer either a bare array or `{items: [...]}`. */
function items<T>(data: T[] | { items: T[] }): T[] {
  return Array.isArray(data) ? data : data.items;
}

const stackPath = (id: string) => `/stacks/${encodeURIComponent(id)}`;

export const stacksApi = {
  list: async (filters: { node_id?: string; status?: string } = {}, opts: { background?: boolean } = {}) =>
    items(
      await request<StackSummary[] | { items: StackSummary[] }>("GET", "/stacks", {
        query: { node_id: filters.node_id, status: filters.status },
        background: opts.background,
      }),
    ),
  get: (id: string, opts: { background?: boolean } = {}) =>
    request<StackDetail>("GET", stackPath(id), { background: opts.background }),
  /** `null` goes back to the detected value. */
  setDatabase: (id: string, hasDatabase: boolean | null) =>
    request<StackDetail | undefined>("PATCH", stackPath(id), { body: { has_database: hasDatabase } }),
  /** `null` goes back to the default (included). */
  setIncluded: (id: string, componentId: string, included: boolean | null) =>
    request<StackComponent | undefined>("PATCH", `${stackPath(id)}/components/${encodeURIComponent(componentId)}`, {
      body: { included },
    }),
  /** Removes a missing stack from the catalogue; `name` is typed by the user as confirmation. */
  remove: (id: string, name: string) => request<unknown>("DELETE", stackPath(id), { body: { name } }),
  readDefinition: (id: string) => request<{ operation_id: string }>("POST", `${stackPath(id)}/definition/read`),
};

export const operationsApi = {
  get: (id: string) =>
    request<OperationInfo>("GET", `/operations/${encodeURIComponent(id)}`, { background: true }),
};

/** Saved definitions: administrators only. Views and diffs are masked by the central. */
export const definitionsApi = {
  list: async (stackId: string) =>
    items(await request<DefinitionVersion[] | { items: DefinitionVersion[] }>("GET", `${stackPath(stackId)}/definitions`)),
  view: (stackId: string, version: number) =>
    request<DefinitionContent>("GET", `${stackPath(stackId)}/definitions/${version}`),
  diff: (stackId: string, version: number, against: number) =>
    request<DefinitionDiff>("GET", `${stackPath(stackId)}/definitions/${version}/diff`, { query: { against } }),
  /** Clear content (step-up, audited). Callers keep it in component state only. */
  reveal: (stackId: string, version: number, totp: string) =>
    request<DefinitionContent>("POST", `${stackPath(stackId)}/definitions/${version}/reveal`, { totp }),
  download: async (stackId: string, version: number, totp: string) => {
    const res = await send("POST", `${stackPath(stackId)}/definitions/${version}/download`, { totp });
    return res.blob();
  },
};

const instancePath = (id: string) => `/portainer-instances/${encodeURIComponent(id)}`;

export const portainerApi = {
  list: async () =>
    items(await request<PortainerInstance[] | { items: PortainerInstance[] }>("GET", "/portainer-instances")),
  create: (body: PortainerInstanceInput, totp: string) =>
    request<PortainerInstance>("POST", "/portainer-instances", { body, totp }),
  update: (id: string, body: PortainerInstanceInput, totp: string) =>
    request<PortainerInstance>("PATCH", instancePath(id), { body, totp }),
  remove: (id: string, name: string, totp: string) =>
    request<unknown>("DELETE", instancePath(id), { body: { name }, totp }),
  test: (id: string) => request<PortainerTestResult>("POST", `${instancePath(id)}/test`),
  /** The full address for one typed without https://: HTTPS first, then HTTP; no key is sent. */
  address: (address: string) =>
    request<{ url: string; certificate: PortainerCertificate | null }>("POST", "/portainer-instances/address", { body: { address } }),
  /** The certificate a Portainer address presents; nothing is stored and no key is sent. */
  certificate: (url: string) => request<PortainerCertificate>("POST", "/portainer-instances/certificate", { body: { url } }),
  environments: async (id: string) =>
    items(
      await request<PortainerEnvironment[] | { items: PortainerEnvironment[] }>("GET", `${instancePath(id)}/environments`),
    ),
  /** Backup of the configuration: settings, state per destination, copies. */
  backups: (id: string, opts: { background?: boolean } = {}) =>
    request<PortainerBackups>("GET", `${instancePath(id)}/backups`, { background: opts.background }),
  saveBackupSettings: (id: string, body: PortainerBackupSettings, totp: string) =>
    request<PortainerBackupSettings>("PUT", `${instancePath(id)}/backup-settings`, { body, totp }),
  /** `recreate`: the destination whose vanished repository may start again, empty. */
  backupNow: (id: string, recreate?: string) =>
    request<{ operation_id: string }>("POST", `${instancePath(id)}/backups`, recreate ? { body: { recreate } } : {}),
  removedBackups: () => request<PortainerRemovedBackups[]>("GET", "/portainer-backups/removed"),
  /** The archive as Portainer encrypted it; its password is another call with another code. */
  downloadBackup: async (id: string, runId: string, totp: string) => {
    const res = await send("POST", `${instancePath(id)}/backups/${encodeURIComponent(runId)}/download`, { totp });
    return res.blob();
  },
  /** Callers keep the password in component state only, and drop it when they close. */
  backupPassword: (id: string, runId: string, totp: string) =>
    request<{ password: string }>("POST", `${instancePath(id)}/backups/${encodeURIComponent(runId)}/password`, { totp }),
};

// --- Stage 6: activity and backups ------------------------------------------------------------

const opPath = (id: string) => `/operations/${encodeURIComponent(id)}`;

export const activityApi = {
  list: (filters: ActivityFilters, cursor: string | null = null, opts: { background?: boolean } = {}) =>
    request<ActivityPage>("GET", "/operations", {
      query: { ...filters, cursor, limit: 50 },
      background: opts.background,
    }),
  get: (id: string, opts: { background?: boolean } = {}) =>
    request<ActivityDetail>("GET", opPath(id), { background: opts.background }),
  /** Lines after `afterSeq`, oldest first; `level` keeps that level and the more severe ones. */
  logs: (id: string, afterSeq: number, level: LogLevel | null = null, opts: { background?: boolean } = {}) =>
    request<ActivityLogPage>("GET", `${opPath(id)}/logs`, {
      query: { after_seq: afterSeq, level, limit: 500 },
      background: opts.background,
    }),
  cancel: (id: string) => request<{ id: string; state: string }>("POST", `${opPath(id)}/cancel`),
  /** Closes an operation whose outcome is unknown as failed: stack name typed again, step-up. */
  close: (id: string, stackName: string, totp: string) =>
    request<{ id: string; state: string }>("POST", `${opPath(id)}/close`, { body: { name: stackName }, totp }),
};

export const backupApi = {
  start: (stackId: string) => request<BackupStarted>("POST", `${stackPath(stackId)}/backup`),
  copies: (stackId: string, opts: { background?: boolean } = {}) =>
    request<BackupCopy[]>("GET", `${stackPath(stackId)}/copies`, { background: opts.background }),
  downtime: (stackId: string, opts: { background?: boolean } = {}) =>
    request<BackupDowntime[]>("GET", `${stackPath(stackId)}/downtime`, { background: opts.background }),
  estimate: (stackId: string, opts: { background?: boolean } = {}) =>
    request<BackupEstimate>("GET", `${stackPath(stackId)}/estimate`, { background: opts.background }),
  saveSettings: (stackId: string, settings: BackupSettings) =>
    request<BackupSettings>("PUT", `${stackPath(stackId)}/backup-settings`, { body: settings }),
};

// Stage 11: "restore an existing installation" (setup code) and the recovery report (admin).
export const recoveryApi = {
  kinds: () => request<{ kinds: string[] }>("GET", "/setup/restore/kinds", { allowUnauthorized: true }),
  inspect: (code: string, masterKey: string, destination: RestoreDestination) =>
    request<RestoreCatalogInfo>("POST", "/setup/restore/inspect", {
      setupCode: code,
      allowUnauthorized: true,
      body: { master_key: masterKey, destination },
    }),
  apply: (code: string, masterKey: string, destination: RestoreDestination, snapshotId: string) =>
    request<RestoreApplyResponse>("POST", "/setup/restore/apply", {
      setupCode: code,
      allowUnauthorized: true,
      body: { master_key: masterKey, destination, snapshot_id: snapshotId },
    }),
  report: () => request<{ report: RecoveryReport | null }>("GET", "/recovery/report"),
  catalog: () => request<CatalogCopyState>("GET", "/recovery/catalog"),
  /** ``recreate``: key of the one destination whose vanished catalog copy may be started again. */
  copy: (recreate?: string) =>
    request<{ results: CatalogCopyResult[] }>("POST", "/recovery/catalog/copy", recreate ? { body: { recreate } } : {}),
  compare: () => request<{ report: RecoveryReport | null }>("POST", "/recovery/compare"),
  /** The recovery hold after a restore from the catalog (admin). `background`: an automatic
   * refresh, which does not extend the session. */
  hold: (opts: { background?: boolean } = {}) =>
    request<RecoveryHold>("GET", "/recovery/hold", { background: opts.background }),
  /** The old central is off: the hold ends (step-up code). */
  confirmHold: (totp: string) => request<RecoveryHold>("POST", "/recovery/hold/confirm", { totp }),
};
