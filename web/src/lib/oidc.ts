/** Leaves for the provider's sign-in page (a full navigation; replaced in the tests). */
export const browser = {
  go(url: string): void {
    window.location.assign(url);
  },
};

const RETURN_TO = "ferryway.oidc.returnTo";

/** Where to go after the sign-in: the trip to the provider loses the page's address. */
export function rememberReturn(path: unknown): void {
  try {
    if (typeof path === "string" && path) sessionStorage.setItem(RETURN_TO, path);
    else sessionStorage.removeItem(RETURN_TO);
  } catch {
    // Without storage the sign-in ends on the Overview.
  }
}

export function takeReturn(): string | null {
  try {
    const path = sessionStorage.getItem(RETURN_TO);
    sessionStorage.removeItem(RETURN_TO);
    return path;
  } catch {
    return null;
  }
}
