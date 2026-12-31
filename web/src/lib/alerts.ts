import type { AlertItem, Severity } from "@/api/alerts";

/** Parameters holding an ISO 8601 time (formatted in the user's language). */
const TIME_PARAMS = new Set(["since", "expires"]);

/** The parameters of an alert as display strings for the message catalog. */
export function displayParams(
  item: Pick<AlertItem, "params">,
  formatTime: (iso: string) => string,
): Record<string, string> {
  const out: Record<string, string> = {};
  for (const [key, value] of Object.entries(item.params)) {
    if (value === null || value === undefined) out[key] = "–";
    else if (Array.isArray(value)) out[key] = value.length ? value.join(", ") : "–";
    else if (TIME_PARAMS.has(key) && typeof value === "string") out[key] = formatTime(value);
    else out[key] = String(value);
  }
  return out;
}

/** Placeholders a title may use, so a missing parameter reads as a dash, not as empty text. */
export const TITLE_PARAMS = [
  "stack",
  "node",
  "destination",
  "rounds",
  "stacks",
  "since",
  "operation",
  "from_node",
  "to_node",
  "expires",
  "user",
  "version",
  "round",
  "succeeded",
  "failed",
  "skipped",
  "stacks_succeeded",
  "stacks_failed",
  "stacks_skipped",
  "container",
  "container_state",
  "duration_s",
  "num_errors",
  "portainer",
];

/** Message key of an alert's title: the event's `title` / `resolved`, or its variant
 * (`titleCatalog` for the `catalog` variant: a destination's catalog repository) when the
 * catalog has one. */
export function titleKey(
  item: Pick<AlertItem, "event" | "params">,
  resolved: boolean,
  known: (key: string) => boolean,
): string {
  const base = `alerts.events.${item.event}.${resolved ? "resolved" : "title"}`;
  const variant = item.params.variant;
  if (typeof variant === "string" && /^[a-z]+$/.test(variant)) {
    const key = `${base}${variant.charAt(0).toUpperCase()}${variant.slice(1)}`;
    if (known(key)) return key;
  }
  return base;
}

export function titleParams(
  item: Pick<AlertItem, "params">,
  formatTime: (iso: string) => string,
): Record<string, string> {
  return { ...Object.fromEntries(TITLE_PARAMS.map((p) => [p, "–"])), ...displayParams(item, formatTime) };
}

/** Events whose `reason` parameter (a fixed failure code) is explained, and where: backup
 * failures with the operation reasons, catalog copies, integrity checks, restores and
 * migrations with their own texts. */
const REASON_GROUPS: Record<string, string> = {
  backup_failed: "activity.reasons",
  catalog_copy_failed: "alerts.catalogReasons",
  integrity_check_failed: "alerts.checkReasons",
  portainer_backup_failed: "alerts.portainerBackupReasons",
  restore_test_failed: "alerts.restoreTestReasons",
  second_copy_failed: "alerts.secondCopyReasons",
  agent_outdated: "alerts.agentUpdateReasons",
  stack_needs_choice: "alerts.stackChoiceReasons",
  // A restore, unless the alert's variant says otherwise (below).
  stack_not_restarted: "alerts.restoreReasons",
};

/** Texts of an event's variant, when they differ from the event's own. */
const VARIANT_REASON_GROUPS: Record<string, string> = {
  "stack_not_restarted.migration": "alerts.migrationReasons",
};

export function reasonKey(
  event: string,
  code: unknown,
  known: (key: string) => boolean,
  variant?: unknown,
): { key: string; code: string } | null {
  if (typeof code !== "string" || !code) return null;
  const group = VARIANT_REASON_GROUPS[`${event}.${String(variant)}`] ?? REASON_GROUPS[event];
  if (!group) return null;
  const key = `${group}.${code}`;
  return { key: known(key) ? key : "alerts.message.reasonCode", code };
}

export const SEVERITY_TONE: Record<Severity, "danger" | "warning" | "info" | "neutral"> = {
  critical: "danger",
  high: "danger",
  medium: "warning",
  low: "info",
  info: "neutral",
};

/** Message key of a delivery error code (`http_<status>` maps to the generic HTTP message). */
export function deliveryErrorKey(code: string | null): { key: string; status?: string } {
  if (!code) return { key: "alerts.errors.other" };
  const http = /^http_(\d{3})$/.exec(code);
  if (http) return { key: "alerts.errors.http", status: http[1] };
  const known = ["timeout", "unreachable", "tls", "redirect", "telegram_refused", "decrypt_failed", "smtp_auth", "smtp_no_tls", "smtp_sender", "smtp_recipient", "smtp_refused"];
  return { key: known.includes(code) ? `alerts.errors.${code}` : "alerts.errors.other" };
}

/** Message key of an API error code of the alerts endpoints, or null. */
export function apiErrorKey(code: string | null): string | null {
  const known = [
    "channel_name_taken",
    "channel_invalid",
    "placeholder_unknown",
    "body_invalid",
    "secret_missing",
    "address_invalid",
    "password_in_clear",
    "secrets_required",
    "not_lasting",
    "already_closed",
    "decrypt_failed",
  ];
  return code && known.includes(code) ? `alerts.errors.${code}` : null;
}
