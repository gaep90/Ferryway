// Browser storage for per-browser conveniences (theme, language before sign-in).
// Storage can be missing or blocked: every access is guarded. Never store secrets here.

export function readPref(key: string): string | null {
  try {
    return window.localStorage.getItem(key);
  } catch {
    return null;
  }
}

export function writePref(key: string, value: string): void {
  try {
    window.localStorage.setItem(key, value);
  } catch {
    // Not persisted: the choice still applies to this page.
  }
}

/** Drops a choice this browser no longer uses. */
export function forgetPref(key: string): void {
  try {
    window.localStorage.removeItem(key);
  } catch {
    // Storage blocked: nothing was stored either.
  }
}
