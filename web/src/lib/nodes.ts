// Display rules for nodes (docs/dev/stage3-design.md, "Channel" and "Web UI").
import type { NodeInfo } from "@/api/types";

/** Highest protocol version the central speaks (central `SUPPORTED_PROTOCOL_VERSIONS`).
 * Used only when the central does not send `agent_outdated` itself. */
export const CURRENT_PROTOCOL_VERSION = 1;

/** Oldest supported Docker Engine major version (central `MIN_DOCKER_MAJOR`), for messages. */
export const MIN_DOCKER_MAJOR = 28;

/** Clock difference above which certificates may be judged wrongly (design: 60 s). */
export const CLOCK_SKEW_LIMIT_MS = 60_000;

/** Lifetime of a registration command (design: token valid 15 minutes). */
export const ENROLLMENT_TTL_MS = 15 * 60_000;

/** List refresh while the page is visible (design: polling every 5 s). */
export const NODES_POLL_MS = 5_000;

export type NodeState = "connected" | "unreachable" | "revoked";

export function nodeState(node: NodeInfo): NodeState {
  if (node.status === "revoked") return "revoked";
  // `reachable` already includes the 90 s heartbeat rule; the browser clock is not used for it.
  const reachable = typeof node.reachable === "boolean" ? node.reachable : node.connected === true;
  return reachable ? "connected" : "unreachable";
}

export function isOutdated(node: NodeInfo): boolean {
  if (node.status === "revoked") return false;
  if (typeof node.agent_outdated === "boolean") return node.agent_outdated;
  return typeof node.protocol_version === "number" && node.protocol_version < CURRENT_PROTOCOL_VERSION;
}

/** Absolute clock difference in ms when it is above the limit, else null. */
export function clockSkew(node: NodeInfo): number | null {
  if (node.status === "revoked" || typeof node.clock_skew_ms !== "number") return null;
  const skew = Math.abs(node.clock_skew_ms);
  return skew > CLOCK_SKEW_LIMIT_MS ? skew : null;
}

export function dockerDown(node: NodeInfo): boolean {
  return nodeState(node) === "connected" && node.docker_reachable === false;
}

/** Docker Engine older than the supported minimum (computed by the central). */
export function dockerOutdated(node: NodeInfo): boolean {
  return node.status !== "revoked" && node.docker_outdated === true;
}

/**
 * Local deadline of a registration command. The browser clock may differ from the central's,
 * so `expires_at` is trusted only when it lies within the token lifetime from now; otherwise the
 * full lifetime from receipt is used.
 */
export function enrollmentDeadline(expiresAt: string, now: number = Date.now()): number {
  const remaining = Date.parse(expiresAt) - now;
  if (!Number.isFinite(remaining) || remaining <= 0 || remaining > ENROLLMENT_TTL_MS) return now + ENROLLMENT_TTL_MS;
  return now + remaining;
}

/** "m:ss" for a countdown. */
export function formatCountdown(ms: number): string {
  const total = Math.max(0, Math.ceil(ms / 1000));
  const minutes = Math.floor(total / 60);
  const seconds = total % 60;
  return `${minutes}:${String(seconds).padStart(2, "0")}`;
}

/** Same node name. The central compares names exactly (case included), so does the UI. */
export function sameNodeName(a: string, b: string): boolean {
  return a === b;
}

/** Longest node name accepted by the form; the central checks the exact rule. */
export const NODE_NAME_MAX = 64;
