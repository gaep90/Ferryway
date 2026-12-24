import type { PortainerBackupCopy } from "@/api/types";

/** Why a backup of Portainer's configuration failed: codes of the alert
 * `portainer_backup_failed` and of `targets[].failure_code`. */
export const PORTAINER_BACKUP_FAILURES = [
  "key_refused",
  "unreachable",
  "timeout",
  "certificate_changed",
  "archive_incomplete",
  "archive_unknown_format",
  "archive_too_large",
  "destination_unreachable",
  "repository_missing",
  "repository_locked",
  "master_key_wrong",
  "backup_failed",
] as const;

/** Message of a failure code; an unknown one is named in a sentence. */
export function backupFailure(code: string): { key: string; params: { code: string } } {
  const known = (PORTAINER_BACKUP_FAILURES as readonly string[]).includes(code);
  return { key: known ? `alerts.portainerBackupReasons.${code}` : "alerts.message.reasonCode", params: { code } };
}

/** Name of the downloaded file: the instance and the time of the copy, as the page shows it. */
export function backupFileName(instance: string, copy: Pick<PortainerBackupCopy, "created_at">): string {
  const name = instance.replace(/[^A-Za-z0-9_-]+/g, "-").replace(/^-+|-+$/g, "") || "portainer";
  const at = new Date(copy.created_at);
  const two = (n: number) => String(n).padStart(2, "0");
  const day = `${at.getFullYear()}-${two(at.getMonth() + 1)}-${two(at.getDate())}`;
  return `${name}-${day}-${two(at.getHours())}${two(at.getMinutes())}.tar.gz.encrypted`;
}

/** Shows where Portainer's log gives the setup token (its own container name is the user's). */
export const SETUP_TOKEN_COMMAND = "docker logs <container>";
export const SETUP_TOKEN_LINE = "setup_token=";
