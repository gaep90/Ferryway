// Shapes of the central API (/api/v1) as described in docs/dev/stage2-design.md.
// Fields marked "assumed" are not fixed by the design; the client tolerates their absence.

export type Role = "admin" | "observer";
/** A language code (see SUPPORTED_LOCALES in @/i18n). */
export type Language = string;
export type AuditOutcome = "success" | "failure" | "denied";

export interface User {
  id: string;
  username: string;
  role: Role;
  language: Language;
  disabled: boolean;
  created_at: string;
  /** True once the user confirmed TOTP. */
  mfa_enrolled: boolean;
}

export type SetupStepName =
  | "admin"
  | "admin_totp"
  | "master_key"
  | "master_key_confirm"
  | "globals"
  | "finish";

export interface SetupStatus {
  mode: "setup" | "ready";
  step?: SetupStepName | string | number | null;
  /** Group numbers (1-based) to retype; set only at step master_key_confirm. */
  confirm_groups?: number[] | null;
}

export interface SetupAdminResponse {
  otpauth: string;
  secret?: string;
}

export interface RecoveryCodesResponse {
  recovery_codes: string[];
}

export interface MasterKeyResponse {
  master_key: string;
  /** Numbers (1-based, as shown next to each group) of the key groups the user must type back. */
  confirm_groups: number[];
}

export interface SetupGlobals {
  agent_host: string;
  agent_port: number;
  timezone: string;
  language: Language;
}

export interface LoginResponse {
  challenge_id: string;
  purpose: "login" | "enrol";
  otpauth?: string;
}

export interface MfaResponse {
  user: User;
  /** Assumed: returned once after a first-time enrolment. */
  recovery_codes?: string[];
}

export interface NewUser {
  username: string;
  password: string;
  role: Role;
  language: Language;
}

export interface UserPatch {
  role?: Role;
  disabled?: boolean;
}

export interface AuditEntry {
  id: string;
  at: string;
  actor: string;
  actor_name?: string | null;
  action: string;
  target?: string | null;
  ip?: string | null;
  outcome: AuditOutcome;
  detail?: Record<string, unknown> | null;
}

export interface AuditFilters {
  actor?: string;
  action?: string;
  outcome?: AuditOutcome | "";
  from?: string;
  to?: string;
}

export interface AuditPage {
  items: AuditEntry[];
  /** Total number of matching entries, when the server reports it. */
  total: number | null;
}

// Nodes (docs/dev/stage3-design.md, "Data model" and "Enrolment"). The design fixes the node
// fields; `reachable` and `agent_outdated` are derived by the central (api/nodes.py, NodeOut).

export type NodeStatus = "active" | "revoked";

export interface NodeInfo {
  id: string;
  name: string;
  status: NodeStatus;
  agent_version?: string | null;
  protocol_version?: number | null;
  docker_version?: string | null;
  docker_api_version?: string | null;
  docker_engine_id?: string | null;
  architecture?: string | null;
  last_seen_at?: string | null;
  /** Channel open (informational). */
  connected?: boolean;
  /** Channel open and last frame less than 90 s ago, computed by the central. */
  reachable?: boolean;
  /** Difference between the agent clock and the central clock, in milliseconds. */
  clock_skew_ms?: number | null;
  docker_reachable?: boolean | null;
  /** Short reason when Docker does not answer on the node (never contains secrets). */
  docker_error?: string | null;
  /** The Docker Engine is older than the minimum Ferryway supports (computed by the central). */
  docker_outdated?: boolean;
  /** protocol_version is older than the central's current version (computed by the central). */
  agent_outdated?: boolean;
  created_at: string;
}

/** One-time answer of POST /nodes/enrollment: `token` is a secret and appears inside `command`. */
export interface NodeEnrollment {
  token: string;
  expires_at: string;
  command: string;
  ca_fingerprint: string;
  agent_url: string;
}

/** Answer of DELETE /nodes/{id}: the command to remove the agent container by hand. */
export interface NodeDeleteResponse {
  id: string;
  name: string;
  removal_command: string;
}
