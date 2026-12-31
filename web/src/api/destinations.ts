// Destinations, repositories and the stack's destination (stage 5). Secrets are write-only:
// the central never returns them, and these types have no field that could hold one on the way
// back (`secrets_set` only says which ones are stored).
import { request } from "./client";

export type DestinationKind = "local" | "nfs" | "smb" | "sftp" | "ftp" | "s3";
export type FtpTls = "explicit" | "implicit" | "none";

export interface TestStep {
  name: "host_key" | "connect" | "write_read_delete" | "free_space" | "existing_data" | string;
  ok: boolean;
  duration_ms: number;
  message: string | null;
  warning: boolean;
}

export interface TestResult {
  ok: boolean;
  steps: TestStep[];
  space: { total: number | null; used: number | null; free: number | null } | null;
  host_key: string | null;
  host_key_fingerprint: string | null;
  existing_data: boolean;
}

export interface Destination {
  id: string;
  name: string;
  kind: DestinationKind;
  role: "primary" | "secondary";
  root: string;
  enabled: boolean;
  status: "ok" | "failing" | "disabled";
  status_since: string | null;
  last_error: string | null;
  process: "running" | "starting" | "stopped";
  params: Record<string, unknown>;
  secrets_set: Record<string, boolean>;
  warnings: string[];
  /** SHA-256 fingerprint of the pinned SFTP host key. */
  host_key_fingerprint: string | null;
  last_test_at: string | null;
  last_test_result: TestResult | null;
  space_total: number | null;
  space_used: number | null;
  space_free: number | null;
  space_at: string | null;
  repository_count: number;
  stack_count: number;
  created_at: string;
  updated_at: string;
}

export interface DestinationForm {
  kind: DestinationKind;
  root: string;
  params: Record<string, unknown>;
  /** Write-only; only the fields typed by the user. */
  secrets: Record<string, string>;
}

export interface DestinationInput extends DestinationForm {
  name: string;
}

export interface DestinationPatch {
  name?: string;
  root?: string;
  enabled?: boolean;
  params?: Record<string, unknown>;
  secrets?: Record<string, string>;
}

export interface Repository {
  id: string;
  stack_id: string;
  stack_name: string;
  node_name: string | null;
  destination_id: string;
  destination_name: string;
  path: string;
  status: "ready" | "missing" | "password_mismatch" | "unreachable" | "check_failed";
  restic_id: string | null;
  repo_version: number | null;
  last_check_at: string | null;
  last_check_result: Record<string, unknown> | null;
  created_at: string;
}

export interface KeptElsewhere {
  destination_id: string;
  destination_name: string;
  copies: number;
  /** Copies the repository there no longer lists. */
  missing?: number;
  /** A schedule of the stack still sends copies there. */
  scheduled?: boolean;
}

export interface StackDestination {
  stack_id: string;
  destination_id: string | null;
  destination_name: string | null;
  /** Live copies on the current destination: a change then needs a choice (move or keep). */
  copies?: number;
  /** The destination change in progress (an operation), if any. */
  change_operation_id?: string | null;
  /** Copies left on other destinations by earlier changes (listed and restorable there). */
  kept_elsewhere?: KeptElsewhere[];
}

/** Answer of POST /destinations/{id}/forget: what left the catalog. */
export interface ForgetResult {
  id: string;
  name: string;
  repositories: number;
  copies: number;
  unknown_snapshots: number;
}

const path = (id: string) => `/destinations/${encodeURIComponent(id)}`;

export const destinationsApi = {
  list: (opts: { background?: boolean } = {}) => request<Destination[]>("GET", "/destinations", { background: opts.background }),
  /** Runs the add-destination test on a form; nothing is saved. */
  testForm: (body: DestinationForm) => request<TestResult>("POST", "/destinations/test", { body }),
  create: (body: DestinationInput, totp: string) => request<Destination>("POST", "/destinations", { body, totp }),
  update: (id: string, body: DestinationPatch, totp: string) =>
    request<Destination>("PATCH", path(id), { body, totp }),
  remove: (id: string, name: string, totp: string) => request<unknown>("DELETE", path(id), { body: { name }, totp }),
  /** Removes a disabled destination from the catalog with every copy listed on it (owner
   * decisions of 15 and 17 Dec); the files on it are not touched. */
  forget: (id: string, name: string, totp: string) =>
    request<ForgetResult>("POST", `${path(id)}/forget`, { body: { name }, totp }),
  test: (id: string) => request<TestResult>("POST", `${path(id)}/test`),
  repositories: (query: { destination_id?: string; stack_id?: string } = {}, opts: { background?: boolean } = {}) =>
    request<Repository[]>("GET", "/repositories", { query, background: opts.background }),
  createRepository: (stackId: string) =>
    request<{ repository: Repository; created: boolean; message: string | null }>("POST", "/repositories", {
      body: { stack_id: stackId },
    }),
  stackDestination: (stackId: string, opts: { background?: boolean } = {}) =>
    request<StackDestination>("GET", `/stacks/${encodeURIComponent(stackId)}/destination`, { background: opts.background }),
  setStackDestination: (stackId: string, destinationId: string, keepCopies = false) =>
    request<StackDestination>("PUT", `/stacks/${encodeURIComponent(stackId)}/destination`, {
      body: keepCopies ? { destination_id: destinationId, keep_copies: true } : { destination_id: destinationId },
    }),
  /** Move the stack and its copies (copied, verified, then removed from the old destination):
   * a step-up code and the stack name typed again. Returns the operation. */
  moveStack: (stackId: string, destinationId: string, name: string, totp: string) =>
    request<{ operation_id: string }>("POST", `/stacks/${encodeURIComponent(stackId)}/destination/move`, {
      body: { destination_id: destinationId, name },
      totp,
    }),
  /** Delete every copy of the stack on an old destination (left there by a change that kept
   * them; owner decision of 15 Dec): the stack name typed again and a step-up code. Returns
   * the operation. */
  deleteOldCopies: (stackId: string, destinationId: string, name: string, totp: string) =>
    request<{ operation_id: string }>("POST", `/stacks/${encodeURIComponent(stackId)}/old-copies/delete`, {
      body: { destination_id: destinationId, name },
      totp,
    }),
};
