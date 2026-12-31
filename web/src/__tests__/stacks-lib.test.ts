import { describe, expect, it } from "vitest";
import { ApiError } from "@/api/client";
import type { StackComponent } from "@/api/types";
import { errorKey } from "@/lib/errors";
import {
  containerCounts,
  diffLineKind,
  hasDatabase,
  installableEnvironment,
  isChoosable,
  isIncluded,
  portainerVersionSupported,
  stackKind,
  validPortainerUrl,
  warningCodes,
} from "@/lib/stacks";
import { COMPOSE, COMPOSE_DETAIL, ENVIRONMENTS } from "./stack-fixtures";

const comp = (patch: Partial<StackComponent>): StackComponent => ({ id: "c", kind: "volume", key: "v", ...patch });

describe("stack display rules", () => {
  it("labels units as Compose project, Portainer stack or Container", () => {
    expect(stackKind({ kind: "compose" })).toBe("compose");
    expect(stackKind({ kind: "compose", portainer_stack_id: 3 })).toBe("portainer");
    expect(stackKind({ kind: "compose", definition_source: "portainer" })).toBe("portainer");
    expect(stackKind({ kind: "portainer" })).toBe("portainer");
    expect(stackKind({ kind: "single" })).toBe("container");
    expect(stackKind({ kind: "container" })).toBe("container");
  });

  it("offers the include choice for volumes, binds and images that are not locked", () => {
    expect(isChoosable(comp({ kind: "volume" }))).toBe(true);
    expect(isChoosable(comp({ kind: "bind" }))).toBe(true);
    expect(isChoosable(comp({ kind: "image" }))).toBe(true);
    expect(isChoosable(comp({ kind: "container" }))).toBe(false);
    expect(isChoosable(comp({ kind: "network" }))).toBe(false);
    expect(isChoosable(comp({ kind: "bind", locked_reason: "system_path" }))).toBe(false);
  });

  it("computes the effective choice: locked, else override, else included", () => {
    expect(isIncluded(comp({}))).toBe(true);
    expect(isIncluded(comp({ included_override: false }))).toBe(false);
    expect(isIncluded(comp({ included: true, locked_reason: "network_volume" }))).toBe(false);
    expect(isIncluded(comp({ included: false, included_override: null }))).toBe(false);
  });

  it("counts containers without one-off runs when the central sends no counts", () => {
    const { containers_running: _r, containers_total: _t, ...bare } = COMPOSE;
    expect(containerCounts(bare, COMPOSE_DETAIL.components)).toEqual({ running: 2, total: 2 });
    expect(containerCounts(bare)).toBeNull();
  });

  it("treats an unknown database flag as a database", () => {
    expect(hasDatabase({})).toBe(true);
    expect(hasDatabase({ has_database_detected: false })).toBe(false);
    expect(hasDatabase({ has_database_detected: true, has_database_override: false })).toBe(false);
  });

  it("splits warnings into code and detail and drops free text", () => {
    expect(
      warningCodes({
        warnings: ["helper_failed", "helper_failed", "built_locally:web", "a password=x", "Upper:x", "error: password=fake-x", "future_code:fake-secret"],
      }),
    ).toEqual([
      { code: "helper_failed", detail: "" },
      { code: "built_locally", detail: "web" },
      // Free text after a code-like prefix: only the prefix is kept, never the rest.
      { code: "error", detail: "" },
      { code: "future_code", detail: "" },
    ]);
    expect(warningCodes(null)).toEqual([]);
  });

  it("classifies unified diff lines", () => {
    expect(["--- a", "+++ b", "@@ -1 +1 @@", "+x", "-y", " z"].map(diffLineKind)).toEqual(["meta", "meta", "hunk", "add", "del", "ctx"]);
  });

  it("offers only supported, up and unlinked environments for an agent installation", () => {
    expect(ENVIRONMENTS.filter(installableEnvironment).map((e) => e.name)).toEqual(["agent-free", "edge-site"]);
  });

  it("checks Portainer addresses and versions", () => {
    expect(validPortainerUrl("https://portainer.example.test:9443")).toBe(true);
    expect(validPortainerUrl("http://192.0.2.10:9000")).toBe(true);
    expect(validPortainerUrl("https://user:secret@portainer.example.test")).toBe(false);
    expect(validPortainerUrl("portainer.example.test")).toBe(false);
    expect(portainerVersionSupported("2.39.9")).toBe(true);
    expect(portainerVersionSupported("2.45.5")).toBe(true);
    expect(portainerVersionSupported("2.27.0")).toBe(false);
    expect(portainerVersionSupported(null)).toBeNull();
  });

  it("maps stage 4 errors by flow", () => {
    expect(errorKey(new ApiError(409, null), "component")).toBe("errors.componentLocked");
    expect(errorKey(new ApiError(409, "name_taken"), "portainer")).toBe("errors.portainerNameTaken");
    expect(errorKey(new ApiError(409, "name_taken"), "createNode")).toBe("errors.nodeNameTaken");
    expect(errorKey(new ApiError(502, null), "portainer")).toBe("errors.portainerUnreachable");
    expect(errorKey(new ApiError(503, null), "nodeOperation")).toBe("errors.nodeOffline");
    expect(errorKey(new ApiError(409, null), "portainerInstall")).toBe("errors.portainerInstallConflict");
    expect(errorKey(new ApiError(400, null), "deleteStack")).toBe("errors.stackNameMismatch");
    expect(errorKey(new ApiError(409, "engine_in_use"), "portainerInstall")).toBe("errors.environmentLinked");
    expect(errorKey(new ApiError(409, "component_not_choosable"), "component")).toBe("errors.componentNotChoosable");
    expect(errorKey(new ApiError(409, "node_not_connected"), "nodeOperation")).toBe("errors.nodeOffline");
    expect(errorKey(new ApiError(502, "key_refused"), "portainer")).toBe("errors.portainerKeyRejected");
  });
});
