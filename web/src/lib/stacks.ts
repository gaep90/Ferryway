// Display rules for stacks, components and definitions (docs/dev/stage4-design.md, "Web UI").
// Every value derived from the API shape is computed here, so a change of the central's JSON
// is a change of this file only.
import type {
  ComponentKind,
  DefinitionDrift,
  DefinitionFlags,
  OperationStatus,
  PortainerEnvironment,
  StackComponent,
  StackHealth,
  StackSummary,
} from "@/api/types";

/** Stacks list refresh while the page is visible (design: polling every 5 s). */
export const STACKS_POLL_MS = 5_000;

/** Interval between status checks of a fast read (inventory, definition read). */
export const OPERATION_POLL_MS = 2_000;

/** How a unit is labelled: a Compose project, a Portainer stack or a standalone container. */
export type StackKindLabel = "compose" | "portainer" | "container";

export function stackKind(stack: Pick<StackSummary, "kind" | "portainer_stack_id" | "definition_source">): StackKindLabel {
  if (stack.kind === "single" || stack.kind === "container") return "container";
  if (stack.kind === "portainer") return "portainer";
  const portainer =
    (stack.portainer_stack_id !== null && stack.portainer_stack_id !== undefined && stack.portainer_stack_id !== "") ||
    stack.definition_source === "portainer";
  return portainer ? "portainer" : "compose";
}

/** Definition state shown in the list: `pending` until a first read has happened. */
export type DriftState = DefinitionDrift | "pending";

export function driftState(stack: Pick<StackSummary, "definition_drift">): DriftState {
  return stack.definition_drift ?? "pending";
}

/** Tone of each definition state; `not_applicable` is the normal state of containers and
 * Portainer stacks, so it reads as fine, not as a warning. */
export const DRIFT_TONE: Record<DriftState, "success" | "warning" | "danger" | "neutral"> = {
  none: "success",
  not_applicable: "success",
  newer: "warning",
  moved: "danger",
  unknown: "warning",
  pending: "neutral",
};

export interface StackWarning {
  code: string;
  /** What the warning is about (a service, a volume or a path); may be empty. */
  detail: string;
}

/** Codes whose detail is a service, volume or network name or a host path (agent,
 * internal/definition/read.go); the detail of any other code is never shown. */
const DETAIL_CODES = new Set([
  "built_locally",
  "anonymous_volume",
  "env_file_outside_working_dir",
  "inspect_failed",
  "config_files_comma",
  "service_not_deployed",
]);

/** Warnings of a stack, from `code` or `code:detail` entries (agent and central). Entries whose
 * code is not a short machine code are dropped and details are kept only for the codes above:
 * free text is never shown. */
export function warningCodes(flags: DefinitionFlags | null | undefined): StackWarning[] {
  if (!Array.isArray(flags?.warnings)) return [];
  const seen = new Set<string>();
  const out: StackWarning[] = [];
  for (const w of flags.warnings) {
    if (typeof w !== "string") continue;
    const at = w.indexOf(":");
    const code = at < 0 ? w : w.slice(0, at);
    const detail = at < 0 || !DETAIL_CODES.has(code) ? "" : w.slice(at + 1).slice(0, 256);
    const key = `${code}:${detail}`;
    if (!/^[a-z][a-z0-9_]{1,63}$/.test(code) || seen.has(key)) continue;
    seen.add(key);
    out.push({ code, detail });
  }
  return out;
}

/** Warning codes that have their own explanation (agent: internal/definition; central:
 * definitions/process.py); others are shown as their code. */
export const KNOWN_WARNINGS = [
  "compose_version_differs",
  "helper_unavailable",
  "helper_failed",
  "compose_version_failed",
  "compose_config_hash_failed",
  "compose_config_json_failed",
  "compose_labels_incomplete",
  "config_files_comma",
  "anonymous_volume",
  "env_file_outside_working_dir",
  "built_locally",
  "inspect_failed",
  "additional_files",
  "definition_too_large",
  "compose_path_is_system_path",
  "service_not_deployed",
] as const;
export type KnownWarning = (typeof KNOWN_WARNINGS)[number];

export function isKnownWarning(code: string): code is KnownWarning {
  return (KNOWN_WARNINGS as readonly string[]).includes(code);
}

/** Order of the component sections on the stack page. */
export const COMPONENT_KINDS: readonly ComponentKind[] = ["container", "volume", "bind", "image", "network"];

/** Kinds with an include/exclude choice (owner decision of 10 Dec: volumes, binds, images). */
export const CHOOSABLE_KINDS: readonly ComponentKind[] = ["volume", "bind", "image"];

export function isChoosable(component: StackComponent): boolean {
  if (typeof component.choosable === "boolean") return component.choosable;
  return CHOOSABLE_KINDS.includes(component.kind) && !component.locked_reason;
}

/** Effective choice: locked → excluded; else the override; else included (the default). */
export function isIncluded(component: StackComponent): boolean {
  if (component.locked_reason) return false;
  if (typeof component.included === "boolean") return component.included;
  return component.included_override ?? true;
}

export function isOneOff(component: StackComponent): boolean {
  return component.summary?.compose?.oneoff === true;
}

export type HealthState = StackHealth | "unknown";

/** Health of the stack: the central's value, else derived from the containers (one-off excluded). */
export function stackHealth(stack: StackSummary, components?: StackComponent[]): HealthState {
  if (stack.health) return stack.health;
  const containers = (components ?? []).filter((c) => c.kind === "container" && !isOneOff(c) && c.present !== false);
  if (containers.length === 0) return "unknown";
  const health = containers.map((c) => c.summary?.health ?? "");
  if (health.includes("unhealthy")) return "unhealthy";
  if (health.includes("starting")) return "starting";
  if (health.includes("healthy")) return "healthy";
  return "none";
}

/** Health of one container from its inspect value ("" means no health check). */
export function containerHealth(health: string | null | undefined): HealthState {
  if (health === "") return "none";
  if (health === "healthy" || health === "unhealthy" || health === "starting") return health;
  return "unknown";
}

/** Running and total containers (one-off excluded): the central's counts, else derived. */
export function containerCounts(
  stack: StackSummary,
  components?: StackComponent[],
): { running: number; total: number } | null {
  if (typeof stack.containers_total === "number") {
    return { running: stack.containers_running ?? 0, total: stack.containers_total };
  }
  if (!components) return null;
  const containers = components.filter((c) => c.kind === "container" && !isOneOff(c) && c.present !== false);
  return { running: containers.filter((c) => c.summary?.state === "running").length, total: containers.length };
}

export type DatabaseChoice = "auto" | "yes" | "no";

export function databaseChoice(stack: Pick<StackSummary, "has_database_override">): DatabaseChoice {
  if (stack.has_database_override === true) return "yes";
  if (stack.has_database_override === false) return "no";
  return "auto";
}

/** Effective "contains a database": override, else detected; unsure counts as yes. */
export function hasDatabase(stack: Pick<StackSummary, "has_database" | "has_database_override" | "has_database_detected">): boolean {
  if (typeof stack.has_database === "boolean") return stack.has_database;
  if (typeof stack.has_database_override === "boolean") return stack.has_database_override;
  return stack.has_database_detected !== false;
}

/** Operation states after which nothing more happens. */
export function isFinished(status: OperationStatus): boolean {
  return !["pending", "sent", "running"].includes(status);
}

/** An agent older than stage 4 answers the new operation types with "unknown type". */
export function agentOutdated(detail: string | null | undefined): boolean {
  return typeof detail === "string" && /unknown[_ ]type|agent[_ ]outdated/i.test(detail);
}

/** Line class of a unified diff line: added, removed, hunk header or context. */
export function diffLineKind(line: string): "add" | "del" | "hunk" | "meta" | "ctx" {
  if (line.startsWith("+++") || line.startsWith("---")) return "meta";
  if (line.startsWith("@@")) return "hunk";
  if (line.startsWith("+")) return "add";
  if (line.startsWith("-")) return "del";
  return "ctx";
}

/** Sizes in the user's language (bytes, kB, MB...). */
export function formatBytes(bytes: number | null | undefined, locale: string): string {
  if (typeof bytes !== "number" || !Number.isFinite(bytes)) return "";
  const units = ["byte", "kilobyte", "megabyte", "gigabyte"] as const;
  let value = bytes;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return new Intl.NumberFormat(locale, {
    style: "unit",
    unit: units[unit],
    unitDisplay: "short",
    maximumFractionDigits: unit === 0 ? 0 : 1,
  }).format(value);
}

// Portainer (docs/dev/stage4-design.md, "Portainer").

/** Portainer environment types Ferryway uses: 1 Docker API or socket, 2 Portainer Agent on Docker. */
export const SUPPORTED_ENVIRONMENT_TYPES: readonly number[] = [1, 2];

export function environmentSupported(env: PortainerEnvironment): boolean {
  if (typeof env.supported === "boolean") return env.supported;
  return SUPPORTED_ENVIRONMENT_TYPES.includes(env.type);
}

export function environmentUp(env: PortainerEnvironment): boolean {
  return env.status === 1;
}

/** Environments where an agent can be installed: supported type, up, no node linked, engine ID
 * not shared with another node or environment. */
export function installableEnvironment(env: PortainerEnvironment): boolean {
  return environmentSupported(env) && environmentUp(env) && !env.node_id && env.match !== "duplicate_engine_id";
}

/** Portainer versions checked for stage 4 (2.39.x and 2.45.x); others only get a warning. */
export function portainerVersionSupported(version: string | null | undefined): boolean | null {
  if (!version) return null;
  return /^2\.(39|45)\./.test(version);
}

export type TlsMode = "system" | "pinned" | "ca";

export function urlIsHttp(url: string): boolean {
  return /^http:\/\//i.test(url.trim());
}

/** An http(s) address with a host; the central checks the exact rule. */
export function validPortainerUrl(url: string): boolean {
  try {
    const parsed = new URL(url.trim());
    return (parsed.protocol === "https:" || parsed.protocol === "http:") && parsed.hostname !== "" && !parsed.username && !parsed.password;
  } catch {
    return false;
  }
}

export function looksLikePem(text: string): boolean {
  return /-----BEGIN CERTIFICATE-----[\s\S]+-----END CERTIFICATE-----/.test(text);
}
