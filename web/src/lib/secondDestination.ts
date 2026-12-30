import { ApiError, request } from "@/api/client";
import { errorKey } from "@/lib/errors";

/** Phase 3: the second destination of a stack. Ferryway copies each backup there afterwards. */
export interface SecondDestination {
  destination_id: string | null;
  destination_name: string | null;
  since: string | null;
  /** Live copies of the stack there. */
  copies: number;
  /** Copies that are only on the main destination. */
  missing: number;
  /** The newest of them (at most 50). */
  missing_copies: { id: string; created_at: string }[];
  last_success_at: string | null;
  last_failure_at: string | null;
  last_reason: string | null;
  next_try_at: string | null;
  /** The copy in progress, if any. */
  operation_id: string | null;
}

export interface PromotedAll {
  promoted: number;
  left: { stack_id: string; name: string; code: string }[];
}

const path = (stackId: string) => `/stacks/${encodeURIComponent(stackId)}/second-destination`;

export const secondDestinationApi = {
  get: (stackId: string, opts: { background?: boolean } = {}) =>
    request<SecondDestination>("GET", path(stackId), { background: opts.background }),
  choose: (stackId: string, destinationId: string) =>
    request<SecondDestination>("PUT", path(stackId), { body: { destination_id: destinationId } }),
  remove: (stackId: string) => request<SecondDestination>("DELETE", path(stackId)),
  promote: (stackId: string, name: string, totp: string) =>
    request<{ operation_id: string }>("POST", `${path(stackId)}/promote`, { body: { name }, totp }),
  promoteAll: (destinationId: string, name: string, totp: string) =>
    request<PromotedAll>("POST", `/destinations/${encodeURIComponent(destinationId)}/promote-seconds`, {
      body: { name },
      totp,
    }),
};

export const SECOND_ERRORS: readonly string[] = [
  "destination_disabled",
  "no_main_destination",
  "same_destination",
  "scheduled_destination",
  "destination_change_running",
  "second_copy_running",
  "no_second",
  "restore_in_progress",
  "migration_open",
  "second_empty",
  "name_mismatch",
];

/** Message key for an error of a second destination route. */
export function secondErrorKey(err: unknown): string {
  if (err instanceof ApiError && err.code && SECOND_ERRORS.includes(err.code)) return `secondDestination.errors.${err.code}`;
  return errorKey(err);
}
