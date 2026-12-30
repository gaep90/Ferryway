// Shapes of the central API (/api/v1) as described in docs/dev/stage2-design.md.
// Fields marked "assumed" are not fixed by the design; the client tolerates their absence.

import type { RetentionCounts } from "./maintenance";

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
  /** Linked to an account of the OIDC provider (phase 3). */
  oidc_linked?: boolean;
  /** False: created by an OIDC sign-in, the only way in for this user. */
  has_password?: boolean;
}

/** The signed-in user. */
export interface Me extends User {
  /** How this user wants the Overview. */
  overview: OverviewPrefs;
}

export type OverviewView = "table" | "calendar" | "docks";
export type OverviewSection = "fix" | "stacks" | "rounds" | "destinations" | "repositories";
export type OverviewColumn = "kind" | "health" | "last" | "days" | "next" | "size";

export interface OverviewPrefs {
  view: OverviewView;
  /** Every section, in the user's order. */
  sections: OverviewSection[];
  /** Sections left out; never "stacks". */
  hidden: OverviewSection[];
  /** Columns of the table shown; their order is fixed. */
  columns: OverviewColumn[];
  density: "comfortable" | "compact";
  grouping: "node" | "problems";
  /** Days of the calendar. */
  days: 7 | 14 | 28;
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
  /** Proposed address and port for the agents. */
  agent_host?: string | null;
  agent_port?: number | null;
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
  user: Me;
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

export interface AgentUpdate {
  state: "waiting" | "updating" | "failed" | "by_hand";
  /** Why the last update failed (a code). */
  reason: string | null;
  /** When it is tried again by itself. */
  retry_at: string | null;
  /** The version it goes to. */
  version: string;
}

export interface NodeSettings {
  cert_lifetime_seconds: number;
  agent_image: string;
  agent_auto_update: boolean;
  /** The address of the nodes outside the network; null while there is none. */
  public_host?: string | null;
  public_port?: number;
}

/** Who answers at the public address, seen from the central. */
export type PublicAddressCheck = "ok" | "name_not_found" | "unreachable" | "other_certificate";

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
  /** Set while the agent is older than the central (phase 3). */
  agent_update?: AgentUpdate | null;
  created_at: string;
  // Stage 4 (docs/dev/stage4-design.md, "Data model" and "Web UI", node page).
  portainer_instance_id?: string | null;
  portainer_endpoint_id?: number | null;
  portainer_match?: "matched" | "none" | "duplicate_engine_id" | null;
  inventory_received_at?: string | null;
  /** No inventory yet, or the last one is older than 30 minutes (computed by the central). */
  inventory_stale?: boolean;
  /** It uses the public address. */
  remote?: boolean;
  /** Megabits per second its backups may send; null: no limit. */
  upload_limit_mbit?: number | null;
}

/** GET /nodes/{id}: the node with what its last inventory found outside the stacks. */
export interface NodeDetail extends NodeInfo {
  /** Volumes with a Compose project label whose project has no container. */
  unattached_volumes: string[];
  unattached_networks: string[];
  excluded_ferryway_containers: number;
  /** Agent warning codes (`code` or `code:detail`), never secrets. */
  inventory_warnings: string[];
}

/** Answer of DELETE /nodes/{id} when the agent container was also removed through Portainer. */
export interface NodeDeleteResult {
  command: string | null;
  portainerRemoved: boolean | null;
  /** Machine code of the Portainer failure, when the removal failed. */
  portainerError: string | null;
  /** Another active node runs on the same engine: nothing may be removed there. */
  agentInUse: boolean;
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
  portainer_removed?: boolean | null;
  portainer_error?: string | null;
  agent_in_use?: boolean;
}

// Stage 4: stacks, components, definitions, Portainer (docs/dev/stage4-design.md, "Data model",
// "API" and "Web UI"; central api/stacks.py and api/portainer.py). Fields the client can do
// without are optional, and lib/stacks.ts derives the displayed values in one place.

/** `container` is a standalone container (owner decision of 10 Dec); `single` is the data-model
 * name of the same thing, accepted too. */
export type StackKind = "compose" | "portainer" | "container" | "single";
export type StackStatus = "present" | "missing";
export type DefinitionSource = "portainer" | "compose_files" | "docker";
/** Lower-case names of the protocol's DefinitionDrift values. */
export type DefinitionDrift = "none" | "newer" | "moved" | "unknown" | "not_applicable";
export type StackHealth = "healthy" | "unhealthy" | "starting" | "none" | "unknown";

export interface DefinitionFlags {
  working_dir_mixed?: boolean;
  portainer_unreachable?: boolean;
  portainer_hint?: boolean;
  /** Short warnings, `code` or `code:detail` (for example `built_locally:web`); never secrets. */
  warnings?: string[];
}

export interface StackSummary {
  id: string;
  node_id: string;
  node_name?: string | null;
  key: string;
  kind: StackKind;
  name: string;
  status: StackStatus;
  first_seen_at?: string | null;
  last_seen_at?: string | null;
  portainer_instance_id?: string | null;
  portainer_stack_id?: number | string | null;
  definition_source?: DefinitionSource | null;
  definition_drift?: DefinitionDrift | null;
  definition_flags?: DefinitionFlags | null;
  definition_read_at?: string | null;
  /** Effective value (override, else detected). */
  has_database?: boolean | null;
  has_database_detected?: boolean | null;
  has_database_override?: boolean | null;
  /** Counts without one-off containers. */
  containers_running?: number | null;
  containers_total?: number | null;
  health?: StackHealth | null;
}

export type ComponentKind = "container" | "volume" | "bind" | "network" | "image";
export type LockedReason = "system_path" | "network_volume" | "ferryway";

/** Inventory fields of a component (`summary`): a subset of the protocol messages. */
export interface ComponentSummary {
  // container (InvContainer)
  image_ref?: string;
  state?: string;
  health?: string;
  restart_policy?: string;
  compose?: { service?: string; oneoff?: boolean } | null;
  // volume (InvVolume)
  driver?: string;
  kind?: string;
  anonymous?: boolean;
  // bind (InvMount) and volume mounts
  source?: string;
  destination?: string;
  destinations?: string[];
  read_only?: boolean;
  system_reason?: string;
  // network (InvNetwork)
  scope?: string;
  internal?: boolean;
  // image (InvImage)
  repo_tags?: string[];
  repo_digests?: string[];
  origin?: string;
  size_bytes?: number;
}

export interface StackComponent {
  id: string;
  kind: ComponentKind;
  key: string;
  docker_id?: string | null;
  summary?: ComponentSummary | null;
  present?: boolean;
  /** Effective choice: locked → false, else override, else true. */
  included?: boolean;
  included_override?: boolean | null;
  locked_reason?: LockedReason | null;
  /** Volumes, binds and images that are not locked. */
  choosable?: boolean;
}

export interface StackDetail extends StackSummary {
  components: StackComponent[];
  /** Phase 2: the open migration of this stack, if any. */
  migration?: { id: string; state: string } | null;
  max_downtime_minutes?: number | null;
  full_check?: boolean;
  health_timeout_minutes?: number | null;
}

export type OperationStatus =
  | "pending"
  | "sent"
  | "running"
  | "succeeded"
  | "failed"
  | "cancelled"
  | "skipped"
  | "unknown";

export interface OperationInfo {
  id: string;
  type: string;
  status: OperationStatus;
  /** Safe text or a short code (for example `unknown_type` from an outdated agent). */
  detail?: string | null;
}

export interface DefinitionVersion {
  version: number;
  source: DefinitionSource;
  drift?: DefinitionDrift | null;
  size_bytes?: number | null;
  compose_version?: string | null;
  created_at: string;
}

/** One file or part of a saved definition (a Compose file, `.env`, Portainer, Docker description). */
export interface DefinitionPart {
  /** File path, or `portainer` / `docker` for the non-file parts. */
  name: string;
  role?: string | null;
  content: string;
}

export interface DefinitionContent {
  version: number;
  source?: DefinitionSource;
  /** False only for the clear view (reveal). */
  masked?: boolean;
  parts: DefinitionPart[];
}

export interface DefinitionDiffPart {
  name: string;
  /** Unified diff (3 lines of context) of the masked texts; empty when the part is unchanged. */
  diff: string;
}

export interface DefinitionDiff {
  version: number;
  against: number;
  parts: DefinitionDiffPart[];
}

export interface PortainerInstance {
  id: string;
  name: string;
  url: string;
  allow_http?: boolean;
  tls_mode?: "system" | "ca" | "pinned";
  /** SHA-256 fingerprint of the trusted Portainer certificate, when one is pinned. */
  pinned_cert_sha256?: string | null;
  pinned_cert_not_after?: string | null;
  /** True when the administrator's own CA is stored. */
  has_ca_pem?: boolean;
  version?: string | null;
  /** False for a Portainer version not checked with Ferryway (2.39.x and 2.45.x are). */
  version_supported?: boolean | null;
  last_ok_at?: string | null;
  /** Short safe text; never contains the key. */
  last_error?: string | null;
  created_at?: string;
}

/** Body of POST/PATCH /portainer-instances. `api_key` is write-only; left out on PATCH to keep it. */
export interface PortainerInstanceInput {
  name?: string;
  url?: string;
  api_key?: string;
  allow_http?: boolean;
  pinned_cert_pem?: string | null;
  ca_pem?: string | null;
}

export interface PortainerCertificate {
  sha256: string;
  subject?: string | null;
  san?: string[];
  not_after?: string | null;
  pem: string;
}

export interface PortainerTestResult {
  version?: string | null;
  environment_count?: number | null;
  supported?: boolean | null;
}

export type PortainerMatch = "matched" | "none" | "duplicate_engine_id";

export interface PortainerEnvironment {
  id: number;
  name: string;
  /** Portainer `Type`: 1 Docker API or socket, 2 Agent on Docker; 3 to 7 are not supported. */
  type: number;
  type_name?: string;
  /** Types 1 and 2 only. */
  supported?: boolean;
  /** Portainer `Status`: 1 up, 2 down. */
  status?: number | null;
  engine_id?: string | null;
  node_id?: string | null;
  node_name?: string | null;
  match?: PortainerMatch | null;
}

// Backup of Portainer's configuration (docs/dev/phase2-portainer-design.md, 2.2 "API").

export interface PortainerBackupSettings {
  enabled: boolean;
  /** "HH:MM" in the installation's time zone. */
  at: string;
  /** Monday is 0. */
  weekdays: number[];
  keep: RetentionCounts;
}

/** The latest state of the backup on one destination. */
export interface PortainerBackupTarget {
  destination_id: string;
  name: string;
  last_success_at: string | null;
  /** Machine code of the last failure (`PORTAINER_BACKUP_FAILURES`); null after a good copy. */
  failure_code: string | null;
}

/** One run's archive, on one or more destinations. */
export interface PortainerBackupCopy {
  run_id: string;
  created_at: string;
  portainer_version: string | null;
  size_bytes: number;
  sha256: string;
  destinations: { destination_id: string; name: string }[];
  /** Names of the stacks migrated to another node after this copy. */
  moved_since: string[];
  /** `unchecked`: kept, but its format is unknown to Ferryway. Left out means checked. */
  status?: "ok" | "unchecked";
}

export interface PortainerBackups {
  settings: PortainerBackupSettings;
  next_run_at: string | null;
  running: boolean;
  targets: PortainerBackupTarget[];
  copies: PortainerBackupCopy[];
}

/** Copies of an instance no longer in Ferryway. */
export interface PortainerRemovedBackups {
  instance_id: string;
  instance_name: string;
  copies: PortainerBackupCopy[];
}

export interface PortainerEnrollment {
  node_pending?: { name: string; instance_id: string; endpoint_id: number; container_id?: string } | null;
  expires_at: string;
}

// --- Stage 6: activity (long operations) and backups ------------------------------------------

/** Display state of an operation (`waiting` is the stored `pending`). */
export type ActivityState =
  | "waiting"
  | "sent"
  | "running"
  | "succeeded"
  | "failed"
  | "cancelled"
  | "skipped"
  | "unknown";

export interface ActivityOperation {
  id: string;
  type: string;
  status: OperationStatus;
  state: ActivityState;
  /** Safe text written by the central. */
  detail: string | null;
  /** Short code: `downtime_limit`, `repository_unreachable`, `queue_expired`... */
  failure_reason: string | null;
  warnings: number | null;
  /** Null for the central's own operations (stage 9 maintenance). */
  node_id: string | null;
  node_name: string | null;
  stack_id: string | null;
  stack_name: string | null;
  requested_by: string;
  requested_by_name: string | null;
  copy_kind: string | null;
  retry_of: string | null;
  /** The parent whose locks it runs under (stage 9 window job, stage 10 restore). */
  parent_id?: string | null;
  /** The stage 10 restore of a restore parent, its children and its checks. */
  restore_id?: string | null;
  /** Phase 2: the migration of a migration stretch and of its children. */
  migration_id?: string | null;
  created_at: string;
  sent_at: string | null;
  started_at: string | null;
  finished_at: string | null;
  unknown_since: string | null;
  cancel_requested: boolean;
  duration_s: number | null;
  downtime_ms: number | null;
}

export interface ActivityPage {
  items: ActivityOperation[];
  next_cursor: string | null;
}

export interface ActivityFilters {
  state?: string;
  type?: string;
  stack_id?: string;
  node_id?: string;
  /** Backups of one stack started by hand: only those, or everything else. */
  manual?: boolean;
}

export type ActivityStepState = "pending" | "running" | "done" | "failed" | "skipped";

export interface ActivityStep {
  name: string;
  state: ActivityStepState;
  started_at: string | null;
  finished_at: string | null;
  duration_s: number | null;
  message: string | null;
}

/** Latest progress of the copy (bytes and files read, not uploaded). */
export interface ActivityProgress {
  step: string;
  /** -1 while unknown. */
  percent: number;
  bytes_done: number;
  total_bytes: number;
  files_done: number;
  total_files: number;
  seconds_remaining: number;
  at: string;
}

export interface ActivityResult {
  outcome?: string;
  detail?: string;
  failure?: string;
  snapshot_id?: string;
  stack_touched?: boolean;
  downtime_ms?: number | null;
  complete?: boolean;
  unreadable?: string[];
  unreadable_count?: number;
  /** Why every file was read again while the stack was stopped. */
  full_check?: string | null;
  warnings?: string[];
  summary?: { total_bytes_processed?: number; data_added?: number; total_files_processed?: number } | null;
}

export interface ActivityCopyRef {
  id: string;
  data_snapshot_id: string;
  meta_snapshot_id: string | null;
  status: string;
  complete: boolean;
  size_bytes: number | null;
  data_added_bytes: number | null;
  /** The stack had nothing to copy: the copy holds its definition only. */
  definition_only?: boolean;
}

export interface ActivityDetail extends ActivityOperation {
  steps: ActivityStep[];
  progress: ActivityProgress | null;
  result: ActivityResult | null;
  copy: ActivityCopyRef | null;
  log_lines: number;
  can_cancel: boolean;
  can_close: boolean;
}

export type LogLevel = "debug" | "info" | "warn" | "error";

export interface ActivityLogLine {
  seq: number;
  at: string;
  level: LogLevel;
  text: string;
}

export interface ActivityLogPage {
  lines: ActivityLogLine[];
  /** Next `after_seq`. */
  last_seq: number;
  /** The operation has ended: an empty page means no more lines. */
  finished: boolean;
}

export interface BackupStarted {
  operation_id: string;
  /** The node is busy or offline: the backup waits its turn. */
  queued: boolean;
}

export interface BackupCopy {
  id: string;
  operation_id: string | null;
  repository_id: string;
  /** `scheduled`, `manual`, `pre_restore`... */
  kind: string;
  data_snapshot_id: string;
  meta_snapshot_id: string | null;
  snapshot_time: string | null;
  size_bytes: number | null;
  data_added_bytes: number | null;
  file_count: number | null;
  duration_s: number | null;
  complete: boolean;
  unreadable_count: number;
  downtime_ms: number | null;
  /** `ok` or `meta_pending`. */
  status: string;
  created_at: string;
  /** The stack had nothing to copy: the copy holds its definition only (whole-stack restore only). */
  definition_only?: boolean;
  /** Where the copy lives: after a destination change that kept the copies, a stack has
   * copies on several destinations. */
  destination_id?: string | null;
  destination_name?: string | null;
  /** The same backup on the stack's second destination (phase 3). */
  other_places?: { copy_id: string; destination_id: string | null; destination_name: string | null; status: string }[];
}

export interface BackupDowntime {
  operation_id: string;
  state: string;
  failure_reason: string | null;
  at: string;
  downtime_ms: number | null;
  limit_reached: boolean;
}

export interface BackupEstimate {
  limit_s: number;
  /** The latest backup did not stop the stack: it would have stayed stopped past the limit. */
  question: { operation_id: string; expected_s: number; expected_bytes: number | null; suggested_minutes: number | null } | null;
}

export interface BackupSettings {
  max_downtime_minutes: number;
  health_timeout_minutes: number;
  /** Every file is read again while the stack is stopped. */
  full_check: boolean;
}

// Stage 11: catalog copy and recovery ("restore an existing installation").

/** How to reach a destination in the restore wizard (the destination form of the central). */
export interface RestoreDestination {
  kind: string;
  params: Record<string, unknown>;
  secrets?: Record<string, string>;
  root: string;
}

/** The newest catalog copy found on a destination. */
export interface RestoreCatalogInfo {
  snapshot_id: string;
  created_at: string;
  snapshot_time: string;
  schema_revision: string;
  ferryway_version: string;
  format_version: number;
  counts: Record<string, number>;
  versions: number;
  compatible: boolean;
  reason: string | null;
}

export interface RecoveryDifference {
  kind: string;
  repository_id: string | null;
  destination: string | null;
  count: number | null;
  examples: string[];
  message: string | null;
}

/** Comparison of the catalog with the repositories on the destinations. */
export interface RecoveryReport {
  created_at: string;
  catalog_snapshot: string | null;
  catalog_created_at: string | null;
  catalog_checked: boolean;
  expected_repositories: number | null;
  destinations: { label: string; checked: boolean; repositories: number; readable: number }[];
  differences: RecoveryDifference[];
}

export interface RestoreApplyResponse {
  mode: "ready";
  ca_fingerprint: string | null;
  report: RecoveryReport;
}

/** One destination in the catalog copy state (no secret). */
export interface CatalogTargetState {
  label: string;
  location?: string | null;
  ok: boolean;
  /** Last attempt. */
  at: string;
  last_success_at: string | null;
  snapshot_id: string | null;
  error: string | null;
  code: string | null;
}

/** Stage 11: a central rebuilt from the catalog keeps rounds, backups and clean-up suspended
 * until an administrator confirms that the old central is off. */
export interface RecoveryHold {
  held: boolean;
  /** When the installation was restored (ISO 8601). */
  since: string | null;
  /** Date of the catalog copy it was restored from. */
  catalog_created_at: string | null;
}

export interface CatalogCopyState {
  state: {
    last_attempt_at?: string;
    last_success_at?: string;
    last_reason?: string;
    last_error?: { ok: false; code: string | null } | null;
    targets?: Record<string, CatalogTargetState>;
  };
  pending: boolean;
  keep: number;
}

export interface CatalogCopyResult {
  key: string;
  label: string;
  ok: boolean;
  skipped: boolean;
  snapshot_id: string | null;
  error: string | null;
  code: string | null;
}

/** A read-only API token (phase 3); the token itself is only in the answer of the creation. */
export interface ApiToken {
  id: string;
  name: string;
  created_by: string;
  created_at: string;
  expires_at: string | null;
  last_used_at: string | null;
  state: "active" | "expired" | "revoked" | "user_disabled";
}

/** Settings of the OIDC sign-in (phase 3); the client secret never comes back. */
export interface OidcSettings {
  name: string;
  issuer: string;
  client_id: string;
  ca_pem: string | null;
  enabled: boolean;
  /** The first sign-in of an unknown account creates its user, an observer. */
  create_users: boolean;
}

/** What the central answers when the browser comes back from the provider. */
export interface OidcReturn {
  purpose: "login" | "enrol" | "linked";
  challenge_id: string | null;
  otpauth: string | null;
}

/** Optional telemetry (phase 3): `message` is exactly what is sent. */
export interface TelemetryState {
  enabled: boolean;
  receiver: string | null;
  message: Record<string, unknown>;
  last_sent_at: string | null;
}
