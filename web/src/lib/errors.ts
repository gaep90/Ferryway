import { ApiError, NetworkError, StepUpError } from "@/api/client";

/** Where an error happened: the same status means different things in different flows. */
export type ErrorContext =
  | "generic"
  | "setup"
  | "login"
  | "mfa"
  | "createUser"
  | "createNode"
  | "revokeNode"
  | "deleteNode"
  // Stage 4
  | "component"
  | "deleteStack"
  | "nodeOperation"
  | "portainer"
  | "deletePortainer"
  | "portainerInstall"
  | "portainerBackup"
  // Stage 10
  | "restore"
  // Phase 2
  | "migration";

/** Message key for each machine code the central sends in error bodies (`code`). */
const CODE_KEYS: Record<string, string> = {
  username_invalid: "errors.usernameFormat",
  username_taken: "errors.usernameTaken",
  password_policy: "errors.passwordPolicy",
  current_password_wrong: "errors.currentPasswordWrong",
  last_admin: "errors.lastAdmin",
  not_found: "errors.notFound",
  // A service of the central that is starting or stopping (503).
  unavailable: "errors.unavailable",
  not_ready: "errors.unavailable",
  // Values only a hand-written request can hold.
  invalid_level: "errors.invalidInput",
  invalid_state: "errors.invalidInput",
  invalid_mode: "errors.invalidInput",
  // A restore cannot start while the stack's copies move (owner decision of 11 Dec).
  destination_change_running: "errors.destinationChangeRunning",
  // A copy with the definition only restores the whole stack (owner decision of 11 Dec).
  definition_only_copy: "errors.definitionOnlyCopy",
  login_failed: "errors.badCredentials",
  code_rejected: "errors.codeRejected",
  challenge_gone: "errors.challengeExpired",
  // Phase 3: OIDC sign-in, its link and its settings.
  oidc_off: "errors.oidcOff",
  oidc_expired: "errors.oidcExpired",
  oidc_refused: "errors.oidcRefused",
  oidc_not_linked: "errors.oidcNotLinked",
  oidc_taken: "errors.oidcTaken",
  oidc_username_taken: "errors.oidcUsernameTaken",
  oidc_no_username: "errors.oidcNoUsername",
  oidc_only_sign_in: "errors.oidcOnlySignIn",
  oidc_unreachable: "errors.oidcUnreachable",
  oidc_bad_answer: "errors.oidcBadAnswer",
  oidc_issuer_invalid: "errors.oidcIssuerInvalid",
  oidc_issuer_mismatch: "errors.oidcIssuerMismatch",
  oidc_ca_invalid: "errors.oidcCaInvalid",
  oidc_secret_required: "errors.oidcSecretRequired",
  oidc_origin: "errors.oidcExpired",
  account_locked: "errors.locked",
  too_many_sign_ins: "errors.tooManySignIns",
  busy: "errors.busy",
  step_up_required: "errors.stepUpRejected",
  setup_code_wrong: "errors.setupCodeRejected",
  setup_code_rate_limited: "errors.setupRateLimited",
  setup_completed: "errors.setupConflict",
  wrong_step: "errors.setupConflict",
  enrolment_lost: "errors.enrolmentLost",
  admin_missing: "errors.enrolmentLost",
  master_key_exists: "errors.masterKeyExists",
  master_key_missing: "errors.masterKeyMissing",
  setup_key_missing: "errors.setupKeyMissing",
  groups_invalid: "errors.keyGroupsChanged",
  key_mismatch: "errors.keyMismatch",
  host_invalid: "errors.hostFormat",
  port_invalid: "errors.portRange",
  timezone_invalid: "errors.timezoneInvalid",
  // Stage 11: a central rebuilt from the catalog, held until the old one is confirmed off.
  recovery_hold: "errors.recoveryHold",
  catalog_unavailable: "errors.catalogUnavailable",
  // Nodes (stage 3): codes of NodeError in central/src/ferryway_central/nodes and api/nodes.py
  // (not_found is shared, above).
  name_taken: "errors.nodeNameTaken",
  public_address_missing: "errors.publicAddressMissing",
  public_address_in_use: "errors.publicAddressInUse",
  not_configured: "errors.nodeSetupMissing",
  already_revoked: "errors.nodeAlreadyRevoked",
  name_invalid: "errors.nodeNameFormat",
  name_mismatch: "errors.nodeNameMismatch",
  not_revoked: "errors.nodeNotRevoked",
  // Stage 4: codes of StackError, OperationRefusedError, PortainerError and NodeError in
  // central/src/ferryway_central (stacks, operations, portainer, api/nodes.py).
  component_locked: "errors.componentLocked",
  component_not_choosable: "errors.componentNotChoosable",
  stack_not_missing: "errors.stackNotMissing",
  stack_missing: "errors.stackMissingRead",
  node_not_connected: "errors.nodeOffline",
  node_revoked: "errors.nodeAlreadyRevoked",
  agent_outdated: "errors.agentOutdated",
  definition_too_large: "errors.definitionTooLarge",
  unreachable: "errors.portainerUnreachable",
  timeout: "errors.portainerUnreachable",
  certificate_changed: "errors.portainerCertChanged",
  certificate_untrusted: "errors.portainerCertUntrusted",
  certificate_invalid: "errors.portainerCertInvalid",
  trust_conflict: "errors.portainerTrustConflict",
  key_refused: "errors.portainerKeyRejected",
  api_key_invalid: "errors.portainerKeyFormat",
  api_key_required: "errors.portainerKeyAgain",
  url_invalid: "errors.portainerUrl",
  bad_answer: "errors.portainerBadAnswer",
  too_large: "errors.portainerBadAnswer",
  engine_in_use: "errors.environmentLinked",
  environment_unsupported: "errors.environmentUnsupported",
  environment_down: "errors.environmentDown",
  agent_container_exists: "errors.agentContainerExists",
  pull_failed: "errors.agentImagePull",
  not_portainer: "errors.nodeNotPortainer",
  // Phase 2: restores, destination changes and "back up now" refused while a migration is open.
  migration_open: "errors.migrationOpen",
  migration_in_progress: "errors.migrationInProgress",
  agent_in_use: "errors.agentInUse",
  conflict: "errors.portainerConflict",
};

/** Codes whose meaning depends on the flow (the same code is used for nodes and instances). */
const CONTEXT_CODE_KEYS: Partial<Record<ErrorContext, Record<string, string>>> = {
  portainer: { name_taken: "errors.portainerNameTaken", name_invalid: "errors.invalidInput" },
  // Backup of Portainer's configuration (docs/dev/phase2-portainer-design.md, "API").
  portainerBackup: {
    backup_running: "errors.portainerBackupRunning",
    no_destination: "errors.portainerBackupNoDestination",
    copy_not_found: "errors.portainerBackupCopyGone",
    destination_unreachable: "errors.portainerBackupDestination",
  },
  deletePortainer: { name_mismatch: "errors.portainerNameMismatch" },
  deleteStack: { name_mismatch: "errors.stackNameMismatch", not_unknown: "backup.errors.not_unknown" },
  // Codes of RestoreRefusedError (central/src/ferryway_central/restores/service.py).
  restore: {
    not_cancellable: "errors.restoreNotCancellable",
    name_mismatch: "errors.stackNameMismatch",
    arrival_running: "restore.startAnywayRefused.arrival_running",
    arrival_unreachable: "restore.startAnywayRefused.arrival_unreachable",
    portainer_deploying: "restore.startAnywayRefused.portainer_deploying",
    checks_red: "errors.restoreChecksRed",
    copy_gone: "errors.restoreCopyGone",
    finished: "errors.restoreFinished",
    no_safety_copy: "errors.restoreNoSafetyCopy",
    not_applicable: "errors.restoreNothingToStart",
    not_draft: "errors.restoreNotDraft",
    not_remnant: "errors.restoreNotRemnant",
    not_unknown: "backup.errors.not_unknown",
    not_waiting: "errors.restoreNotWaiting",
    outcome_unknown: "backup.errors.outcome_unknown",
    preflight_stale: "errors.restoreChecksStale",
    restore_in_progress: "errors.restoreInProgress",
    same_node: "errors.restoreSameNode",
    target_missing: "errors.restoreTargetMissing",
    unconfirmed: "errors.restoreUnconfirmed",
    portainer_create_sent: "errors.restorePortainerCreateSent",
  },
  // Codes of the migration routes (docs/dev/phase2-design.md, "Error codes").
  migration: {
    stack_not_migratable: "errors.migrationNotMigratable",
    target_not_eligible: "errors.migrationTargetNotEligible",
    checks_failed: "errors.migrationChecksFailed",
    checks_stale: "errors.migrationChecksStale",
    warnings_not_accepted: "errors.migrationWarningsNotAccepted",
    macvlan_choice_missing: "errors.migrationMacvlanChoice",
    node_busy: "errors.migrationNodeBusy",
    round_running: "errors.migrationRoundRunning",
    arrival_running: "errors.migrationArrivalRunning",
    arrival_unreachable: "errors.migrationArrivalUnreachable",
    arrival_not_running: "errors.migrationArrivalNotRunning",
    origin_unreachable: "errors.migrationOriginUnreachable",
    origin_gone: "errors.migrationOriginGone",
    remnant_running: "errors.migrationRemnantRunning",
    wrong_state: "errors.migrationWrongState",
    name_mismatch: "errors.migrationNameMismatch",
    outcome_unknown: "errors.migrationOutcomeUnknown",
    origin_data_partial: "errors.migrationOriginDataPartial",
    arrival_not_lost: "errors.migrationArrivalNotLost",
    origin_key_taken: "errors.migrationOriginKeyTaken",
    old_stack_running: "errors.migrationOldStackRunning",
    items_changed: "errors.migrationItemsChanged",
    arrival_restart_policy: "errors.migrationArrivalRestartPolicy",
    portainer_deploying: "errors.migrationPortainerDeploying",
    portainer_other_instance: "errors.migrationPortainerOtherInstance",
  },
};

/** The message key for the machine code of `err`, or null when it has no known code. */
export function codeKey(err: unknown, context: ErrorContext = "generic"): string | null {
  if (!(err instanceof ApiError) || !err.code) return null;
  // Portainer answered with a status the central has no code of its own for.
  if (/^http_\d{3}$/.test(err.code)) return "errors.portainerBadAnswer";
  return CONTEXT_CODE_KEYS[context]?.[err.code] ?? CODE_KEYS[err.code] ?? null;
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
  const byCode = codeKey(err, context);
  if (byCode) return byCode;
  const { status } = err;
  // The central answers 502/504 when Portainer or an agent does not answer in time.
  if ((status === 502 || status === 504) && (context === "portainer" || context === "portainerInstall")) {
    return "errors.portainerUnreachable";
  }
  if ((status === 503 || status === 504) && context === "nodeOperation") return "errors.nodeOffline";
  if (status >= 500) return "errors.server";
  switch (status) {
    case 400:
    case 422:
      if (context === "mfa") return "errors.codeRejected";
      if (context === "revokeNode" || context === "deleteNode") return "errors.nodeNameMismatch";
      if (context === "createNode") return "errors.nodeNameFormat";
      if (context === "deleteStack") return "errors.stackNameMismatch";
      if (context === "deletePortainer") return "errors.portainerNameMismatch";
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
      if (context === "component") return "errors.componentLocked";
      if (context === "deleteStack") return "errors.stackNotMissing";
      if (context === "portainer") return "errors.portainerNameTaken";
      if (context === "portainerInstall") return "errors.portainerInstallConflict";
      if (context === "nodeOperation") return "errors.nodeOffline";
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
