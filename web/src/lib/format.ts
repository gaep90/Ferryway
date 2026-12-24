/** One formatter per language: building one costs far more than using it, and a long list
 * formats several dates per row. */
const dateTimeFormats = new Map<string, Intl.DateTimeFormat>();

/** Date and time in the user's language. Unparseable input is returned unchanged. */
export function formatDateTime(value: string | null | undefined, locale: string): string {
  if (!value) return "";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  let format = dateTimeFormats.get(locale);
  if (!format) {
    format = new Intl.DateTimeFormat(locale, { dateStyle: "medium", timeStyle: "medium" });
    dateTimeFormats.set(locale, format);
  }
  return format.format(date);
}

export function formatNumber(value: number, locale: string): string {
  return new Intl.NumberFormat(locale).format(value);
}

/** "12.3 GB" in the user's language (decimal units, like most storage vendors). */
export function formatBytes(value: number | null | undefined, locale: string): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return "";
  const units = ["byte", "kilobyte", "megabyte", "gigabyte", "terabyte", "petabyte"];
  let v = value;
  let i = 0;
  while (v >= 1000 && i < units.length - 1) {
    v /= 1000;
    i += 1;
  }
  return new Intl.NumberFormat(locale, {
    style: "unit",
    unit: units[i],
    unitDisplay: "short",
    maximumFractionDigits: i === 0 ? 0 : 1,
  }).format(v);
}

/** "5 seconds ago", "2 hours ago"... A time slightly in the future (clock difference) reads as now. */
export function formatRelative(value: string | null | undefined, now: number, locale: string): string {
  if (!value) return "";
  const at = Date.parse(value);
  if (Number.isNaN(at)) return value;
  const seconds = Math.max(0, Math.round((now - at) / 1000));
  const rtf = new Intl.RelativeTimeFormat(locale, { numeric: "auto" });
  if (seconds < 60) return rtf.format(-seconds, "second");
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) return rtf.format(-minutes, "minute");
  const hours = Math.round(minutes / 60);
  if (hours < 48) return rtf.format(-hours, "hour");
  return rtf.format(-Math.round(hours / 24), "day");
}

/** A duration as "90 seconds" or "3 minutes", in the user's language. */
export function formatDuration(ms: number, locale: string): string {
  const seconds = Math.round(Math.abs(ms) / 1000);
  if (seconds < 120) return new Intl.NumberFormat(locale, { style: "unit", unit: "second", unitDisplay: "long" }).format(seconds);
  const minutes = Math.round(seconds / 60);
  if (minutes < 120) return new Intl.NumberFormat(locale, { style: "unit", unit: "minute", unitDisplay: "long" }).format(minutes);
  return new Intl.NumberFormat(locale, { style: "unit", unit: "hour", unitDisplay: "long" }).format(Math.round(minutes / 60));
}

const clockFormats = new Map<string, Intl.DateTimeFormat>();
const shortDayFormats = new Map<string, Intl.DateTimeFormat>();

function cached(map: Map<string, Intl.DateTimeFormat>, locale: string, options: Intl.DateTimeFormatOptions) {
  let format = map.get(locale);
  if (!format) {
    format = new Intl.DateTimeFormat(locale, options);
    map.set(locale, format);
  }
  return format;
}

/** "13:07" in the user's language and this browser's time zone. */
export function formatClock(value: string, locale: string): string {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : cached(clockFormats, locale, { timeStyle: "short" }).format(date);
}

/** "today, 13:07", "tomorrow, 13:00", else "17 Dec, 18:41": short enough for a table. */
export function formatDayTime(value: string | null | undefined, now: number, locale: string): string {
  if (!value) return "";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  const today = new Date(now);
  // Noon to noon: a change to summer time does not move the day.
  const noon = (d: Date) => new Date(d.getFullYear(), d.getMonth(), d.getDate(), 12).getTime();
  const days = Math.round((noon(date) - noon(today)) / 86_400_000);
  const day =
    Math.abs(days) <= 1
      ? new Intl.RelativeTimeFormat(locale, { numeric: "auto" }).format(days, "day")
      : date.getFullYear() === today.getFullYear()
        ? cached(shortDayFormats, locale, { day: "numeric", month: "short" }).format(date)
        : new Intl.DateTimeFormat(locale, { dateStyle: "medium" }).format(date);
  return `${day}, ${formatClock(value, locale)}`;
}
