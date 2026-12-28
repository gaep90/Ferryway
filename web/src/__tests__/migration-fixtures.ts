// Fixtures of the phase 2 migration API (docs/dev/phase2-design.md, "REST API"). Invented values
// only: node-example names, RFC 5737 addresses, example.test registry.
import type { MigrationCan, MigrationCheckRow, MigrationDetail, MigrationTargets } from "@/lib/migrations";

export const STACK = "0190a0b2-0000-7000-8000-0000000000c1";
export const NODE_A = "0190a0b2-0000-7000-8000-0000000000a1";
export const NODE_B = "0190a0b2-0000-7000-8000-0000000000a2";
export const NODE_C = "0190a0b2-0000-7000-8000-0000000000a3";
export const MIG = "0190a0b2-0000-7000-8000-0000000000e1";
export const MIG_2 = "0190a0b2-0000-7000-8000-0000000000e2";
export const OP = "0190a0b2-0000-7000-8000-0000000000f1";
export const CHILD = "0190a0b2-0000-7000-8000-0000000000f2";

export const NO_CAN: MigrationCan = {
  cancel: false,
  precopy: false,
  switch: false,
  confirm: false,
  return: false,
  start_origin: false,
  arrival_stop: false,
  remove_prepared: false,
  close: false,
  retry: false,
  retry_cleanup: false,
  portainer_retry: false,
  check: false,
  edit_choices: false,
};

export function row(check: string, outcome: string, level: MigrationCheckRow["level"], params: Record<string, unknown> = {}, changed = false): MigrationCheckRow {
  return { check, outcome, level, params, changed };
}

export function migration(patch: Partial<MigrationDetail> = {}): MigrationDetail {
  return {
    id: MIG,
    stack_id: STACK,
    stack_name: "app-example",
    from_node_id: NODE_A,
    from_node_name: "node-example-a",
    to_node_id: NODE_B,
    to_node_name: "node-example-b",
    state: "ready",
    created_at: "2026-12-14T09:00:00Z",
    updated_at: "2026-12-14T09:01:00Z",
    switched_at: null,
    waiting_days: null,
    failure_reason: null,
    checks: [
      row("ports", "free", "green", { items: [{ port: 8080, protocol: "tcp" }] }),
      row("disk", "enough", "green", { free: 50 * 2 ** 30, need: 2 * 2 ** 30 }),
    ],
    checks_pending: false,
    checked_at: new Date().toISOString(),
    choices: { accepted: [], macvlan_parents: {} },
    precopy: null,
    final_full_check: null,
    operation_id: null,
    steps: [],
    children: [],
    stopped_at: null,
    downtime_ms: null,
    max_downtime_minutes: null,
    failure_step: null,
    route: "portainer",
    route_reason: null,
    addresses: { old_address: "192.0.2.10", new_address: "192.0.2.20", ports: [{ port: 8080, protocol: "tcp" }], macvlan: [] },
    left: null,
    prepared: null,
    can: { ...NO_CAN, cancel: true, precopy: true, check: true, edit_choices: true },
    confirmed_by: null,
    confirmed_at: null,
    retry_of: null,
    expires_at: null,
    ...patch,
  };
}

export const TARGETS: MigrationTargets = {
  migratable: { ok: true, reason: null },
  targets: [
    {
      node_id: NODE_B,
      name: "node-example-b",
      connected: true,
      portainer: { instance_id: "0190a0b2-0000-7000-8000-0000000000b1", environment_name: "env-example-b" },
      architecture: "amd64",
      agent_version: "0.2.0",
      eligible: true,
      reason: null,
      route: "portainer",
    },
    {
      node_id: NODE_C,
      name: "node-example-c",
      connected: true,
      portainer: null,
      architecture: "amd64",
      agent_version: "0.1.0",
      eligible: false,
      reason: "agent_too_old",
      route: "agent",
    },
  ],
};

export function stackDetail(patch: Record<string, unknown> = {}) {
  return {
    id: STACK,
    name: "app-example",
    node_id: NODE_A,
    node_name: "node-example-a",
    kind: "compose",
    status: "present",
    components: [],
    migration: null,
    ...patch,
  };
}
