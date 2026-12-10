// Helpers for TOTP enrolment and code entry. Nothing here logs or stores values.

/** Extracts the base32 secret from an otpauth:// URI, or null. */
export function secretFromOtpauth(uri: string): string | null {
  try {
    return new URL(uri).searchParams.get("secret");
  } catch {
    return null;
  }
}

/** Splits a key into groups of `size` characters for reading or typing. */
export function groupKey(key: string, size = 4): string[] {
  const clean = key.replace(/[\s-]/g, "").toUpperCase();
  const groups: string[] = [];
  for (let i = 0; i < clean.length; i += size) groups.push(clean.slice(i, i + size));
  return groups;
}

/** Splits a master key text (groups joined by dashes) into its groups. */
export function keyGroups(text: string): string[] {
  return text
    .trim()
    .toUpperCase()
    .split(/[-\s]+/)
    .filter((g) => g.length > 0);
}

/** Removes spaces and dashes people type for readability. */
export function cleanCode(value: string): string {
  return value.replace(/[\s-]/g, "");
}

/** A 6-digit TOTP code, once spaces are removed. */
export function isTotp(value: string): boolean {
  return /^\d{6}$/.test(cleanCode(value));
}

/** Recovery codes: letters, digits and dashes; checked by the server. */
export function isRecoveryCode(value: string): boolean {
  return /^[A-Za-z0-9-]{6,64}$/.test(value.trim());
}
