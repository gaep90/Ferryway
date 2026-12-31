// Helpers of the Destinations page (stage 5): the fields of each kind, building the request
// body from the form, byte sizes, and error messages for the destination machine codes.
import { ApiError } from "@/api/client";
import type { Destination, DestinationForm, DestinationKind, FtpTls } from "@/api/destinations";
import { type ErrorContext, errorKey } from "@/lib/errors";

export const KINDS: DestinationKind[] = ["local", "nfs", "smb", "sftp", "ftp", "s3"];
export const S3_PROVIDERS = [
  "Other",
  "Minio",
  "AWS",
  "Ceph",
  "Cloudflare",
  "DigitalOcean",
  "GCS",
  "Hetzner",
  "IDrive",
  "Linode",
  "Scaleway",
  "Wasabi",
] as const;

/** Every field of the form, all kinds together (only the current kind's are sent). */
export interface FormState {
  name: string;
  kind: DestinationKind;
  root: string;
  path: string;
  host: string;
  /** NFS: the shared folder as the server names it, and the user the server sees. */
  exportPath: string;
  uid: string;
  gid: string;
  port: string;
  user: string;
  domain: string;
  share: string;
  sftpAuth: "password" | "key";
  hostKeys: string;
  tls: FtpTls;
  tls12Only: boolean;
  caPem: string;
  provider: string;
  endpoint: string;
  region: string;
  bucket: string;
  forcePathStyle: boolean;
  // Write-only secrets
  password: string;
  privateKey: string;
  accessKeyId: string;
  secretAccessKey: string;
}

export function emptyForm(kind: DestinationKind = "local"): FormState {
  return {
    name: "",
    kind,
    root: "ferryway",
    // The folder ready in the image, on a volume of its own in the provided compose file.
    path: "/srv/ferryway-backup",
    host: "",
    exportPath: "",
    uid: "",
    gid: "",
    port: "",
    user: "",
    domain: "",
    share: "",
    sftpAuth: "password",
    hostKeys: "",
    // Explicit FTPS by default (the specification prefers FTPS).
    tls: "explicit",
    tls12Only: false,
    caPem: "",
    provider: "Other",
    endpoint: "",
    region: "",
    bucket: "",
    forcePathStyle: true,
    password: "",
    privateKey: "",
    accessKeyId: "",
    secretAccessKey: "",
  };
}

const str = (v: unknown) => (typeof v === "string" ? v : v === null || v === undefined ? "" : String(v));

/** The form of a saved destination (secrets left empty: "unchanged"). */
export function formOf(d: Destination): FormState {
  const p = d.params;
  return {
    ...emptyForm(d.kind),
    name: d.name,
    root: d.root,
    path: str(p.path),
    host: str(p.host),
    exportPath: str(p.export),
    uid: str(p.uid),
    gid: str(p.gid),
    port: str(p.port),
    user: str(p.user),
    domain: str(p.domain),
    share: str(p.share),
    sftpAuth: d.secrets_set.private_key ? "key" : "password",
    hostKeys: str(p.host_keys),
    tls: (str(p.tls) || "explicit") as FtpTls,
    tls12Only: Boolean(p.tls12_only),
    caPem: str(p.ca_pem),
    provider: str(p.provider) || "Other",
    endpoint: str(p.endpoint),
    region: str(p.region),
    bucket: str(p.bucket),
    forcePathStyle: p.force_path_style === undefined ? true : Boolean(p.force_path_style),
  };
}

function port(value: string): number | undefined {
  const n = Number.parseInt(value.trim(), 10);
  return Number.isFinite(n) ? n : undefined;
}

function opt(value: string): string | undefined {
  const v = value.trim();
  return v ? v : undefined;
}

/** Fields that must be filled for the kind (secrets only when nothing is stored). */
export function missingFields(f: FormState, stored: Record<string, boolean> = {}): string[] {
  const need: string[] = [];
  const req = (key: keyof FormState) => {
    if (!String(f[key]).trim()) need.push(key);
  };
  if (f.kind === "local") req("path");
  if (f.kind === "nfs") {
    req("host");
    req("exportPath");
  }
  if (f.kind === "smb" || f.kind === "sftp" || f.kind === "ftp") {
    req("host");
    req("user");
  }
  if (f.kind === "smb") req("share");
  if (f.kind === "s3") req("bucket");
  const secret = (key: keyof FormState, storedKey: string) => {
    if (!String(f[key]).trim() && !stored[storedKey]) need.push(key);
  };
  if (f.kind === "smb" || f.kind === "ftp") secret("password", "password");
  if (f.kind === "sftp") {
    if (f.sftpAuth === "key") secret("privateKey", "private_key");
    else secret("password", "password");
  }
  if (f.kind === "s3") {
    secret("accessKeyId", "access_key_id");
    secret("secretAccessKey", "secret_access_key");
  }
  return need;
}

/** The request body of a form: plain parameters of the kind, and only the secrets typed. */
export function formBody(f: FormState): DestinationForm {
  const params: Record<string, unknown> = {};
  const secrets: Record<string, string> = {};
  switch (f.kind) {
    case "local":
      params.path = f.path.trim();
      break;
    case "nfs":
      Object.assign(params, { host: f.host.trim(), export: f.exportPath.trim() });
      if (port(f.uid) !== undefined) params.uid = port(f.uid);
      if (port(f.gid) !== undefined) params.gid = port(f.gid);
      break;
    case "smb":
      Object.assign(params, { host: f.host.trim(), user: f.user.trim(), share: f.share.trim() });
      if (port(f.port)) params.port = port(f.port);
      if (opt(f.domain)) params.domain = opt(f.domain);
      if (f.password) secrets.password = f.password;
      break;
    case "sftp":
      Object.assign(params, { host: f.host.trim(), user: f.user.trim() });
      if (port(f.port)) params.port = port(f.port);
      if (opt(f.hostKeys)) params.host_keys = opt(f.hostKeys);
      if (f.sftpAuth === "key" && f.privateKey.trim()) secrets.private_key = f.privateKey.trim();
      if (f.sftpAuth === "password" && f.password) secrets.password = f.password;
      break;
    case "ftp":
      Object.assign(params, { host: f.host.trim(), user: f.user.trim(), tls: f.tls });
      if (port(f.port)) params.port = port(f.port);
      if (f.tls !== "none") {
        params.tls12_only = f.tls12Only;
        if (opt(f.caPem)) params.ca_pem = opt(f.caPem);
      }
      if (f.password) secrets.password = f.password;
      break;
    case "s3":
      Object.assign(params, { provider: f.provider, bucket: f.bucket.trim(), force_path_style: f.forcePathStyle });
      if (opt(f.endpoint)) params.endpoint = opt(f.endpoint);
      if (opt(f.region)) params.region = opt(f.region);
      if (opt(f.caPem)) params.ca_pem = opt(f.caPem);
      if (f.accessKeyId.trim()) secrets.access_key_id = f.accessKeyId.trim();
      if (f.secretAccessKey) secrets.secret_access_key = f.secretAccessKey;
      break;
  }
  return { kind: f.kind, root: f.root.trim() || "ferryway", params, secrets };
}

/** Clears every secret of the form (after saving or closing it). */
export function forgetSecrets(f: FormState): void {
  f.password = "";
  f.privateKey = "";
  f.accessKeyId = "";
  f.secretAccessKey = "";
}

/** Free space below 10 % or 5 GiB (the "almost full" rule, only when reported). */
export function almostFull(d: Pick<Destination, "space_total" | "space_free">): boolean {
  if (d.space_free === null || d.space_free === undefined) return false;
  const low = d.space_free < 5 * 1024 ** 3;
  const ratio = d.space_total ? d.space_free / d.space_total < 0.1 : false;
  return low || ratio;
}

const CODES: Record<string, string> = {
  name_taken: "destinations.errors.nameTaken",
  invalid_settings: "destinations.errors.invalidSettings",
  test_failed: "destinations.errors.testFailed",
  host_key_required: "destinations.errors.hostKeyRequired",
  role_not_supported: "destinations.errors.roleNotSupported",
  destination_in_use: "destinations.errors.inUse",
  destination_has_repositories: "destinations.errors.hasRepositories",
  destination_has_stacks: "destinations.errors.hasStacks",
  destination_has_schedules: "destinations.errors.hasSchedules",
  name_mismatch: "destinations.errors.nameMismatch",
  stack_has_no_destination: "destinations.errors.stackHasNoDestination",
  repository_busy: "destinations.errors.repositoryBusy",
  repository_locked: "destinations.errors.repositoryLocked",
  restic_failed: "destinations.errors.resticFailed",
  destination_disabled: "destinations.errors.disabled",
  secrets_required: "destinations.errors.secretsRequired",
  path_reserved: "destinations.errors.pathReserved",
  repositories_not_found: "destinations.errors.repositoriesNotFound",
  // Destination change of a stack with copies (owner decision of 11 Dec).
  stack_has_copies: "destinations.change.errors.stackHasCopies",
  destination_change_running: "destinations.change.errors.running",
  destination_has_copies: "destinations.errors.hasCopies",
  destination_not_disabled: "destinations.errors.notDisabled",
  no_copies: "destinations.change.errors.noCopies",
  is_second_destination: "destinations.change.errors.isSecond",
  same_destination: "destinations.change.errors.sameDestination",
  source_disabled: "destinations.change.errors.sourceDisabled",
  source_not_ready: "destinations.change.errors.sourceNotReady",
  target_not_ready: "destinations.change.errors.targetNotReady",
  rounds_running: "destinations.change.errors.roundsRunning",
  copy_in_use: "destinations.change.errors.copyInUse",
  outcome_unknown: "destinations.change.errors.outcomeUnknown",
  too_late: "destinations.change.errors.tooLate",
  backup_in_progress: "destinations.change.errors.backupInProgress",
  recovery_hold: "destinations.change.errors.recoveryHold",
  destination_removed: "destinations.change.errors.destinationRemoved",
  restore_in_progress: "destinations.change.errors.restoreInProgress",
};

/** Message key of an error in the destination flows. */
/** Refusals of "delete the copies on an old destination", with texts of their own. */
const OLD_COPIES_CODES: Record<string, string> = {
  second_destination: "destinations.oldCopies.errors.secondDestination",
  current_destination: "destinations.oldCopies.errors.currentDestination",
  scheduled_destination: "destinations.oldCopies.errors.scheduledDestination",
  no_old_copies: "destinations.oldCopies.errors.noOldCopies",
  copy_pinned: "destinations.oldCopies.errors.copyPinned",
  copy_in_use: "destinations.oldCopies.errors.copyInUse",
  copy_meta_pending: "destinations.oldCopies.errors.copyMetaPending",
  destination_change_running: "destinations.oldCopies.errors.running",
  repository_busy: "destinations.oldCopies.errors.repositoryBusy",
  outcome_unknown: "destinations.oldCopies.errors.outcomeUnknown",
  recovery_hold: "destinations.oldCopies.errors.recoveryHold",
  destination_disabled: "destinations.oldCopies.errors.destinationDisabled",
  destination_failing: "destinations.oldCopies.errors.destinationFailing",
};

export function oldCopiesErrorKey(err: unknown): string {
  if (err instanceof ApiError && err.status !== 403 && err.code && OLD_COPIES_CODES[err.code]) {
    return OLD_COPIES_CODES[err.code]!;
  }
  return destinationErrorKey(err);
}

export function destinationErrorKey(err: unknown, context: ErrorContext = "generic"): string {
  if (err instanceof ApiError && !(err.status === 403) && err.code && CODES[err.code]) return CODES[err.code]!;
  return errorKey(err, context);
}
