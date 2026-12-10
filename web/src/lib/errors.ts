import { ApiError, NetworkError, StepUpError } from "@/api/client";

/** Where an error happened: the same status means different things in different flows. */
export type ErrorContext =
  | "generic"
  | "setup"
  | "login"
  | "mfa"
  | "stepUp"
  | "createUser"
  | "createNode"
  | "revokeNode"
  | "deleteNode";

/** Message key for each machine code the central sends in error bodies (`code`). */
const CODE_KEYS: Record<string, string> = {
  username_invalid: "errors.usernameFormat",
  username_taken: "errors.usernameTaken",
  password_policy: "errors.passwordPolicy",
  current_password_wrong: "errors.currentPasswordWrong",
  last_admin: "errors.lastAdmin",
  not_found: "errors.notFound",
  login_failed: "errors.badCredentials",
  code_rejected: "errors.codeRejected",
  challenge_gone: "errors.challengeExpired",
  account_locked: "errors.locked",
  too_many_sign_ins: "errors.tooManySignIns",
  busy: "errors.busy",
  step_up_required: "errors.stepUpRejected",
  setup_code_wrong: "errors.setupCodeRejected",
  setup_code_rate_limited: "errors.setupRateLimited",
  setup_completed: "errors.setupConflict",
  wrong_step: "errors.setupConflict",
  enrolment_lost: "errors.enrolmentLost",
  master_key_exists: "errors.masterKeyExists",
  master_key_missing: "errors.masterKeyMissing",
  setup_key_missing: "errors.setupKeyMissing",
  groups_invalid: "errors.keyGroupsChanged",
  key_mismatch: "errors.keyMismatch",
  host_invalid: "errors.hostFormat",
  port_invalid: "errors.portRange",
  timezone_invalid: "errors.timezoneInvalid",
  // Nodes (stage 3): codes of NodeError in central/src/ferryway_central/nodes and api/nodes.py
  // (not_found is shared, above).
  name_taken: "errors.nodeNameTaken",
  not_configured: "errors.nodeSetupMissing",
  already_revoked: "errors.nodeAlreadyRevoked",
  name_invalid: "errors.nodeNameFormat",
  name_mismatch: "errors.nodeNameMismatch",
  not_revoked: "errors.nodeNotRevoked",
};

/** The message key for the machine code of `err`, or null when it has no known code. */
export function codeKey(err: unknown): string | null {
  if (!(err instanceof ApiError) || !err.code) return null;
  return CODE_KEYS[err.code] ?? null;
}

/**
 * Maps an error to a message key. Every message says what happened and what to do.
 * Server-provided text is never shown, so the UI cannot echo a secret by mistake: a known
 * machine code picks its own message, otherwise the status decides.
 */
export function errorKey(err: unknown, context: ErrorContext = "generic"): string {
  if (err instanceof NetworkError) return "errors.network";
  if (err instanceof StepUpError) {
    return err.code === "account_locked" ? "errors.stepUpLocked" : "errors.stepUpRejected";
  }
  if (!(err instanceof ApiError)) return "errors.unknown";
  const byCode = codeKey(err);
  if (byCode) return byCode;
  const { status } = err;
  if (status >= 500) return "errors.server";
  switch (status) {
    case 400:
    case 422:
      if (context === "mfa" || context === "stepUp") return "errors.codeRejected";
      if (context === "revokeNode" || context === "deleteNode") return "errors.nodeNameMismatch";
      if (context === "createNode") return "errors.nodeNameFormat";
      return "errors.invalidInput";
    case 401:
      if (context === "setup") return "errors.setupCodeRejected";
      if (context === "login") return "errors.badCredentials";
      if (context === "mfa") return "errors.codeRejected";
      return "errors.sessionExpired";
    case 403:
      return context === "setup" ? "errors.setupCodeRejected" : "errors.forbidden";
    case 404:
    case 410:
      return context === "mfa" ? "errors.challengeExpired" : "errors.notFound";
    case 409:
      if (context === "setup") return "errors.setupConflict";
      if (context === "createUser") return "errors.usernameTaken";
      if (context === "createNode") return "errors.nodeNameTaken";
      if (context === "deleteNode") return "errors.nodeNotRevoked";
      return "errors.conflict";
    case 423:
      return "errors.locked";
    case 429:
      if (context === "setup") return "errors.setupRateLimited";
      if (context === "login" || context === "mfa") return "errors.tooManySignIns";
      return "errors.rateLimited";
    default:
      return "errors.unknown";
  }
}
