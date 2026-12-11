// Invented stacks, components and Portainer data for the stage 4 page tests.
import type { NodeInfo, PortainerEnvironment, PortainerInstance, StackDetail, StackSummary } from "@/api/types";

export const NODE_A: NodeInfo = {
  id: "0190a0b2-0000-7000-8000-0000000000a1",
  name: "node-example",
  status: "active",
  agent_version: "0.4.0",
  protocol_version: 1,
  docker_version: "29.1.0",
  reachable: true,
  connected: true,
  created_at: "2026-12-01T08:00:00Z",
};

export const NODE_B: NodeInfo = { ...NODE_A, id: "0190a0b2-0000-7000-8000-0000000000a2", name: "node-example-2" };

export const COMPOSE: StackSummary = {
  id: "0190a0b2-0000-7000-8000-0000000000c1",
  node_id: NODE_A.id,
  key: "compose:app-example",
  kind: "compose",
  name: "app-example",
  status: "present",
  last_seen_at: "2026-12-10T09:59:30Z",
  definition_source: "compose_files",
  definition_drift: "none",
  definition_flags: {},
  definition_read_at: "2026-12-10T09:00:00Z",
  has_database: true,
  has_database_detected: true,
  has_database_override: null,
  containers_running: 2,
  containers_total: 2,
  health: "healthy",
};

export const PORTAINER_STACK: StackSummary = {
  ...COMPOSE,
  id: "0190a0b2-0000-7000-8000-0000000000c2",
  key: "compose:wiki-example",
  kind: "portainer",
  name: "wiki-example",
  portainer_instance_id: "0190a0b2-0000-7000-8000-0000000000e1",
  portainer_stack_id: 7,
  definition_source: "portainer",
  definition_drift: "not_applicable",
  has_database: false,
  has_database_detected: false,
  containers_running: 1,
  containers_total: 3,
  health: "unhealthy",
};

export const SINGLE: StackSummary = {
  ...COMPOSE,
  id: "0190a0b2-0000-7000-8000-0000000000c3",
  node_id: NODE_B.id,
  key: "container:tool-example",
  kind: "container",
  name: "tool-example",
  definition_source: "docker",
  definition_drift: "not_applicable",
  has_database: false,
  has_database_detected: false,
  containers_running: 0,
  containers_total: 1,
  health: "none",
};

export const MISSING: StackSummary = {
  ...COMPOSE,
  id: "0190a0b2-0000-7000-8000-0000000000c4",
  key: "compose:old-example",
  name: "old-example",
  status: "missing",
  definition_drift: "moved",
  containers_running: 0,
  containers_total: 0,
  health: null,
};

export const COMPOSE_DETAIL: StackDetail = {
  ...COMPOSE,
  node_name: NODE_A.name,
  components: [
    {
      id: "cmp-web",
      kind: "container",
      key: "app-example-web-1",
      present: true,
      summary: {
        image_ref: "registry.example.test/web-example:1.2",
        state: "running",
        health: "healthy",
        restart_policy: "unless-stopped",
        compose: { service: "web", oneoff: false },
      },
    },
    {
      id: "cmp-db",
      kind: "container",
      key: "app-example-db-1",
      present: true,
      summary: { image_ref: "postgres:17", state: "running", health: "", compose: { service: "db" } },
    },
    {
      id: "cmp-run",
      kind: "container",
      key: "app-example-web-run-1a2b",
      present: true,
      summary: { image_ref: "registry.example.test/web-example:1.2", state: "exited", compose: { service: "web", oneoff: true } },
    },
    {
      id: "cmp-vol",
      kind: "volume",
      key: "app-example_data",
      present: true,
      included: true,
      included_override: null,
      summary: { driver: "local", kind: "local", destinations: ["/var/lib/postgresql/data"] },
    },
    {
      id: "cmp-cifs",
      kind: "volume",
      key: "app-example_share",
      present: true,
      included: false,
      locked_reason: "network_volume",
      summary: { driver: "local", kind: "cifs" },
    },
    {
      id: "cmp-bind",
      kind: "bind",
      key: "/srv/app-example/config",
      present: true,
      included: false,
      included_override: false,
      summary: { destination: "/etc/app", read_only: true },
    },
    {
      id: "cmp-sock",
      kind: "bind",
      key: "/run/docker.sock",
      present: true,
      included: false,
      locked_reason: "system_path",
      summary: { destination: "/var/run/docker.sock" },
    },
    {
      id: "cmp-img",
      kind: "image",
      key: "postgres:17",
      present: true,
      included: true,
      summary: { origin: "pulled", size_bytes: 450_000_000 },
    },
    { id: "cmp-net", kind: "network", key: "app-example_default", present: true, summary: { driver: "bridge" } },
  ],
};

export const SINGLE_DETAIL: StackDetail = {
  ...SINGLE,
  node_name: NODE_B.name,
  components: [
    {
      id: "one-ctr",
      kind: "container",
      key: "tool-example",
      present: true,
      summary: { image_ref: "tool-example:3", state: "exited", restart_policy: "no" },
    },
    { id: "one-vol", kind: "volume", key: "tool-example-data", present: true, included: true, summary: { kind: "local" } },
    { id: "one-img", kind: "image", key: "tool-example:3", present: true, included: true, summary: { origin: "built" } },
  ],
};

export const INSTANCE: PortainerInstance = {
  id: "0190a0b2-0000-7000-8000-0000000000e1",
  name: "portainer-example",
  url: "https://portainer.example.test:9443",
  allow_http: false,
  pinned_cert_sha256: "AA:BB:CC:DD:EE:FF:00:11:22:33:44:55:66:77:88:99:AA:BB:CC:DD:EE:FF:00:11:22:33:44:55:66:77:88:99",
  has_ca_pem: false,
  version: "2.45.5",
  last_ok_at: "2026-12-10T09:55:00Z",
  last_error: null,
  created_at: "2026-12-05T08:00:00Z",
};

export const ENVIRONMENTS: PortainerEnvironment[] = [
  { id: 1, name: "local", type: 1, status: 1, engine_id: "ENGINE-A", node_id: NODE_A.id, node_name: NODE_A.name, match: "matched" },
  { id: 2, name: "agent-free", type: 2, status: 1, engine_id: "ENGINE-B", node_id: null, match: "none" },
  { id: 3, name: "agent-down", type: 2, status: 2, engine_id: "ENGINE-C", node_id: null, match: "none" },
  { id: 4, name: "edge-site", type: 4, status: 1, engine_id: null, node_id: null, match: null },
  { id: 5, name: "clone", type: 1, status: 1, engine_id: "ENGINE-D", node_id: null, match: "duplicate_engine_id" },
  { id: 6, name: "kube", type: 5, status: 1, engine_id: null, node_id: null, match: null },
];
