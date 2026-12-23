// What the first panel of a migration's page says, from the migration's state: what is going on,
// where the stack is and whether it runs, and what the user can do next. Pure (keys and
// parameters only), so every state is checked in a unit test. The buttons themselves follow the
// central's `can` flags, never this text.
import { BLOCKED_BY, failureKey, originStartFailed, readiness, returnedWithoutNew, returnUndoing, situationOf, stoppedOnBoth, type MigrationDetail, type Tone } from "@/lib/migrations";

export interface Line {
  key: string;
  params?: Record<string, string | number>;
}

export interface MigrationStatus {
  tone: Tone;
  title: Line;
  /** Why it stopped: a failure reason, shown first. */
  reason: Line | null;
  lines: Line[];
  /** Steps for the user, in order; empty when there is nothing to do but wait. */
  next: Line[];
}

export interface StatusFormat {
  date: (iso: string) => string;
  duration: (ms: number) => string;
}

const P = "migration.status";

/** How long the stack has been down: counted by the page clock, else as the central measured. */
export function downMs(m: Pick<MigrationDetail, "stopped_at" | "downtime_ms">, now: number): number | null {
  if (m.stopped_at) return Math.max(0, now - Date.parse(m.stopped_at));
  return m.downtime_ms;
}

/** The line about the stack itself, or null when the page cannot tell. */
export function situationLine(m: MigrationDetail, names: Record<string, string>, fmt: StatusFormat, now: number): Line | null {
  const where = situationOf(m);
  if (!where) return null;
  const down = where === "down" && ["switching", "rolling_back"].includes(m.state) ? downMs(m, now) : null;
  if (down !== null) return { key: "migration.situation.downFor", params: { ...names, duration: fmt.duration(down) } };
  return { key: `migration.situation.${where}`, params: names };
}

const hasRow = (m: MigrationDetail, check: string, outcome: string) => m.checks.some((r) => r.check === check && r.outcome === outcome);

export function statusOf(m: MigrationDetail, names: { from: string; to: string; stack: string }, fmt: StatusFormat, now: number): MigrationStatus {
  const line = (name: string, params: Record<string, string | number> = {}): Line => ({ key: `${P}.${name}`, params: { ...names, ...params } });
  const reason: Line | null = m.failure_reason ? { key: failureKey(m.failure_reason, m.failure_step), params: { ...names, code: m.failure_reason } } : null;
  const leave = line("leavePage");
  const out = (tone: Tone, title: string, lines: Line[] = [], next: Line[] = [], why: Line | null = null): MigrationStatus => ({
    tone,
    title: line(title),
    reason: why,
    lines,
    next,
  });
  const cancelled = m.failure_reason === "cancelled";
  const blocked = () => {
    const r = readiness(m, now);
    return { ...r, any: !r.ok };
  };
  const solve = (r: ReturnType<typeof blocked>): Line[] => [
    ...(r.macvlanMissing.length ? [line("solveMacvlan")] : []),
    ...(r.red.length > (r.macvlanMissing.length ? 1 : 0) ? [line("solveRed")] : []),
    ...(r.unaccepted.length ? [line("solveYellow")] : []),
    ...(r.stale && !r.red.length && !r.unaccepted.length ? [line("solveStale")] : []),
  ];

  /** Portainer still has the stack on the new node. Where Portainer moved it, that is its only
   * record: deleting it there would delete the original. */
  const moved = m.route === "portainer_move" && m.blocked_by === "portainer_stack_left";
  /** The stack did not come back up on the old node: start it from here when the central offers it. */
  const startAgain = (): Line[] => (m.can.start_origin ? [line("startOldNow"), line("checkOldStackAfter")] : [line("checkOldStack")]);

  const switchedAt = m.switched_at ? [line("switchedAt", { date: fmt.date(m.switched_at) })] : [];

  switch (m.state) {
    case "checking":
      return out("info", "checking", [line("checkingHelp"), leave]);
    case "ready": {
      const r = blocked();
      if (r.any) return out("warning", "blocked", r.red.length ? [line("otherNode")] : [], solve(r), reason);
      return out("info", "ready", [line(hasRow(m, "copy_source", "database_none") ? "readyDatabase" : "readyHelp", {}), line("readyDowntime")], [], reason);
    }
    case "precopying":
      return out("info", "precopying", [line(hasRow(m, "copy_source", "database_none") ? "precopyingDatabase" : "precopyingHelp"), line("precopyingAfter"), leave]);
    case "switch_checking":
      return out("info", "switchChecking", [line("switchCheckingHelp"), leave]);
    case "precopied": {
      const r = blocked();
      // A switch that ended before the stack was stopped comes back here.
      const lines = reason ? [line("switchNotStarted")] : [];
      if (r.any) return out("warning", "blockedSwitch", r.red.length ? [...lines, line("otherNode")] : lines, solve(r), reason);
      return out(reason ? "warning" : "info", "precopied", [...lines, line("precopiedDowntime")], [], reason);
    }
    case "switching":
      return out("info", "switching", [line("switchingHelp"), ...(m.max_downtime_minutes ? [line("switchingLimit", { minutes: m.max_downtime_minutes })] : []), leave]);
    case "rolling_back":
      return out("warning", cancelled ? "undoing" : "rollingBack", [line("rollingBackHelp"), leave], [], reason);
    case "rolled_back": {
      const down = m.downtime_ms !== null ? [line("wasDown", { duration: fmt.duration(m.downtime_ms) })] : [];
      if (originStartFailed(m)) return out("danger", "rolledBackUnhealthy", [], startAgain(), reason);
      return out("warning", cancelled ? "undone" : "rolledBack", [...down, line("rolledBackKept")], [...(cancelled ? [] : [line("solveCause")]), line("tryAgainOrCancel")], reason);
    }
    case "rollback_failed":
      return out(
        "danger",
        "rollbackFailed",
        [line("rollbackFailedHelp")],
        // Without a known outcome of the stop on the old node nothing was created on the new one.
        m.can.start_origin_lost
          ? [line("lostWait"), line("lostRestart")]
          : stoppedOnBoth(m) || ["origin_stop_unknown", "origin_stop_failed"].includes(m.failure_reason ?? "")
            ? [line("startOldNow")]
            : m.blocked_by === "portainer_stack_left"
              ? [line(moved ? "keepInPortainer" : "removeInPortainer"), line("startOld")]
              : [...(m.failure_reason === "portainer_deploy_unknown" ? [line("checkPortainer")] : []), line("stopAgain"), line("startOld")],
        (BLOCKED_BY as readonly string[]).includes(m.blocked_by ?? "") ? { key: `migration.blockedBy.${m.blocked_by}${moved ? "_move" : ""}`, params: names } : stoppedOnBoth(m) ? null : reason,
      );
    case "pending_confirmation":
      if (m.can.return_lost) return out("danger", "arrivalLost", [line("arrivalLostHelp"), ...switchedAt], [line("lostWait"), line("lostRestart")]);
      if (m.arrival_healthy === false) {
        return out("danger", "arrivalDown", switchedAt, [line(m.can.start_new ? "startNew" : "checkNewStack"), ...(m.can.return ? [line("orReturn")] : [])], reason);
      }
      return out(
        "success",
        "switched",
        [
          ...switchedAt,
          ...(m.downtime_ms !== null ? [line("wasDown", { duration: fmt.duration(m.downtime_ms) })] : []),
          line("rounds"),
        ],
        [line("tryIt"), line("updateProxy"), line(m.origin_data === "partial" ? "confirmOrReturnAgain" : "confirmOrReturn")],
      );
    case "returning":
      if (returnUndoing(m)) return out("warning", "returnUndoing", [line("returnUndoingHelp"), leave], [], reason);
      return out("info", "returning", [line(returnedWithoutNew(m) ? "returningLostHelp" : "returningHelp"), leave]);
    case "returned": {
      const lost = returnedWithoutNew(m);
      const data = m.origin_data !== "returned" ? "returnedOldData" : lost ? "returnedCopyData" : "returnedData";
      const lines = [line(data), line(lost ? "returnedLost" : "returnedKept")];
      if (m.failure_reason || originStartFailed(m)) return out("danger", "returnedUnhealthy", lines, startAgain(), reason);
      return out("success", "returned", lines);
    }
    case "cleaning":
      if (m.failure_reason) return out("warning", "cleanupFailed", [line("cleanupFailedHelp")], [line("retryCleanup")], reason);
      return out("info", "cleaning", [line("cleaningHelp"), leave]);
    case "closed": {
      // The steps are those of the last stretch: a clean-up that removed the old copy, or not.
      const cleaned = m.steps.some((s) => s.name === "remove" && s.state === "done");
      return out("success", "closed", m.steps.length ? [line(cleaned ? "closedCleaned" : "closedNotCleaned")] : []);
    }
    case "cancelled":
      return out("neutral", "cancelled", [], [], reason && !cancelled ? reason : null);
    case "failed":
      return out("danger", "failed", [], ["stack_deleted"].includes(m.failure_reason ?? "") ? [] : [line("failedNext")], reason);
  }
}
