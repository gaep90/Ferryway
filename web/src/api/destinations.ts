// Destinations, repositories and the stack's destination (stage 5). Secrets are write-only:
// the central never returns them, and these types have no field that could hold one on the way
// back (`secrets_set` only says which ones are stored).
import { request } from "./client";

export type DestinationKind = "local" | "smb" | "sftp" | "ftp" | "s3";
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

export interface StackDestination {
  stack_id: string;
  destination_id: string | null;
  destination_name: string | null;
}

const path = (id: string) => `/destinations/${encodeURIComponent(id)}`;

export const destinationsApi = {
  list: () => request<Destination[]>("GET", "/destinations"),
  /** Runs the add-destination test on a form; nothing is saved. */
  testForm: (body: DestinationForm) => request<TestResult>("POST", "/destinations/test", { body }),
  create: (body: DestinationInput, totp: string) => request<Destination>("POST", "/destinations", { body, totp }),
  update: (id: string, body: DestinationPatch, totp: string) =>
    request<Destination>("PATCH", path(id), { body, totp }),
  remove: (id: string, name: string, totp: string) => request<unknown>("DELETE", path(id), { body: { name }, totp }),
  test: (id: string) => request<TestResult>("POST", `${path(id)}/test`),
  repositories: (query: { destination_id?: string; stack_id?: string } = {}) =>
    request<Repository[]>("GET", "/repositories", { query }),
  createRepository: (stackId: string) =>
    request<{ repository: Repository; created: boolean; message: string | null }>("POST", "/repositories", {
      body: { stack_id: stackId },
    }),
  stackDestination: (stackId: string) =>
    request<StackDestination>("GET", `/stacks/${encodeURIComponent(stackId)}/destination`),
  setStackDestination: (stackId: string, destinationId: string) =>
    request<StackDestination>("PUT", `/stacks/${encodeURIComponent(stackId)}/destination`, {
      body: { destination_id: destinationId },
    }),
};
