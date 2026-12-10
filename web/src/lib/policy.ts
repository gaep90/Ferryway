/** Password policy of the central (docs/dev/stage2-design.md): Argon2id, at least 12 characters. */
export const MIN_PASSWORD_LENGTH = 12;

/** Username rule of the central (`auth/accounts.py`): 1 to 64 characters, letters without
 * accents, digits and `. _ @ -`, starting with a letter or a digit. */
export const USERNAME_PATTERN = /^[A-Za-z0-9][A-Za-z0-9._@-]{0,63}$/;

export function isUsername(value: string): boolean {
  return USERNAME_PATTERN.test(value);
}

const HOST_LABEL = "[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?";
const HOSTNAME = new RegExp(`^(?=.{1,253}$)${HOST_LABEL}(?:\\.${HOST_LABEL})*$`);
const IPV4 = /^(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)$/;

function isIpv6(value: string): boolean {
  if (!/^[0-9A-Fa-f:.]+$/.test(value) || !value.includes(":")) return false;
  try {
    // The URL parser accepts exactly the valid IPv6 literals.
    new URL(`http://[${value}]/`);
    return true;
  } catch {
    return false;
  }
}

/** Agent host rule of the central (`setup/wizard.py`): a DNS name or an IP address. */
export function isAgentHost(value: string): boolean {
  return IPV4.test(value) || HOSTNAME.test(value) || isIpv6(value);
}
