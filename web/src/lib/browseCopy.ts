import { ApiError, request } from "@/api/client";
import { errorKey } from "@/lib/errors";

/** Phase 3: open a copy, walk its folders and download from it (administrators). */
export interface BrowseItem {
  kind: string;
  name: string;
  path: string;
}
export interface BrowseEntry {
  name: string;
  kind: "dir" | "file" | "symlink" | "other";
  path: string;
  size: number | null;
  modified: string | null;
}
export interface BrowseFolder {
  path: string;
  entries: BrowseEntry[];
  truncated: boolean;
}

const copyPath = (id: string) => `/copies/${encodeURIComponent(id)}`;
const query = (ticket: string, path: string) => new URLSearchParams({ ticket, path }).toString();

export const browseApi = {
  open: (copyId: string, totp: string) =>
    request<{ ticket: string; items: BrowseItem[] }>("POST", `${copyPath(copyId)}/browse`, { totp }),
  folder: (copyId: string, ticket: string, path: string) =>
    request<BrowseFolder>("GET", `${copyPath(copyId)}/files?${query(ticket, path)}`),
  /** A plain link: the browser saves the stream itself, whatever its size. */
  downloadUrl: (copyId: string, ticket: string, path: string) => `/api/v1${copyPath(copyId)}/download?${query(ticket, path)}`,
};

const ERRORS: readonly string[] = [
  "browse_expired",
  "nothing_to_browse",
  "source_disabled",
  "source_unreachable",
  "repository_busy",
  "downloads_busy",
  "not_downloadable",
  "not_found",
  "unavailable",
];

/** Message key for an error of a browse route. */
export function browseErrorKey(err: unknown): string {
  if (err instanceof ApiError && err.code && ERRORS.includes(err.code)) return `browse.errors.${err.code}`;
  return errorKey(err);
}

export interface Crumb {
  name: string;
  path: string;
}
/** The way from the item to ``path``: the item first, then each folder. */
export function crumbs(item: BrowseItem, path: string): Crumb[] {
  const out = [{ name: item.name, path: item.path }];
  let at = item.path.replace(/\/$/, "");
  for (const part of path.slice(at.length).split("/").filter(Boolean)) {
    at += `/${part}`;
    out.push({ name: part, path: at });
  }
  return out;
}
