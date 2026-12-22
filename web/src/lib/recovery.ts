import { ApiError } from "@/api/client";
import { errorKey } from "@/lib/errors";

/** Stage 11 helpers: messages of the installation restore and of the catalog copies. */

/** Error codes of "restore an installation" (setup) with their own message. */
const INSTALLATION_CODES: Record<string, string> = {
  master_key_invalid: "recovery.errors.keyInvalid",
  master_key_wrong: "recovery.errors.keyWrong",
  master_key_exists: "recovery.errors.keyExists",
  catalog_not_found: "recovery.errors.notFound",
  catalog_too_new: "recovery.errors.tooNew",
  catalog_invalid: "recovery.errors.invalid",
  catalog_no_schema: "recovery.errors.invalid",
  catalog_unknown_table: "recovery.errors.invalid",
  destination_unreachable: "recovery.errors.unreachable",
  destination_invalid: "recovery.errors.destinationInvalid",
  kind_unsupported: "recovery.errors.kindUnsupported",
  snapshot_gone: "recovery.errors.snapshotGone",
  restic_unavailable: "recovery.errors.resticMissing",
  host_key_required: "destinations.errors.hostKeyRequired",
};

/** Message key of an error while restoring an installation from its catalog copy. */
export function installationErrorKey(err: unknown): string {
  const code = err instanceof ApiError ? err.code : null;
  return (code && INSTALLATION_CODES[code]) || errorKey(err, "setup");
}

/** Codes of a failed catalog copy and their messages. */
const CATALOG_COPY_CODES: Record<string, string> = {
  catalog_not_found: "recovery.panel.errors.missing",
  master_key_wrong: "recovery.panel.errors.keyWrong",
  repository_locked: "recovery.panel.errors.locked",
  destination_unreachable: "recovery.panel.errors.unreachable",
  destination_invalid: "recovery.panel.errors.invalid",
  host_key_required: "recovery.panel.errors.invalid",
  kind_unsupported: "recovery.panel.errors.kind",
  catalog_invalid: "recovery.panel.errors.export",
  catalog_unknown_table: "recovery.panel.errors.export",
  catalog_no_schema: "recovery.panel.errors.export",
  catalog_export_failed: "recovery.panel.errors.export",
  catalog_copy_failed: "recovery.panel.errors.general",
};

/** Message key of a failed catalog copy's code, or null when the code is not known. */
export function catalogCopyErrorKey(code: string | null | undefined): string | null {
  return (code && CATALOG_COPY_CODES[code]) || null;
}
