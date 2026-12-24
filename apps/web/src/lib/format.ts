const dateFormatterCache = new Map<string, Intl.DateTimeFormat>();
const dateTimeFormatterCache = new Map<string, Intl.DateTimeFormat>();
const timeFormatterCache = new Map<string, Intl.DateTimeFormat>();
const isoDateFormatterCache = new Map<string, Intl.DateTimeFormat>();

export function resolveSafeTimeZone(timeZone?: string | null, fallback = "UTC"): string {
  const candidate = typeof timeZone === "string" ? timeZone.trim() : "";
  if (!candidate) return fallback;
  try {
    new Intl.DateTimeFormat("en-GB", { timeZone: candidate });
    return candidate;
  } catch {
    return fallback;
  }
}

export function resolveIntlLocale(uiLocale?: "en" | "ur" | string | null): string {
  return uiLocale === "ur" ? "ur-PK" : "en-GB";
}

function getDateFormatter(timeZone: string, locale: string): Intl.DateTimeFormat {
  const key = `${locale}|${timeZone}`;
  let formatter = dateFormatterCache.get(key);
  if (!formatter) {
    formatter = new Intl.DateTimeFormat(locale, {
      timeZone,
      day: "2-digit",
      month: "short",
      year: "numeric",
    });
    dateFormatterCache.set(key, formatter);
  }
  return formatter;
}

function getDateTimeFormatter(timeZone: string, locale: string): Intl.DateTimeFormat {
  const key = `${locale}|${timeZone}`;
  let formatter = dateTimeFormatterCache.get(key);
  if (!formatter) {
    formatter = new Intl.DateTimeFormat(locale, {
      timeZone,
      day: "2-digit",
      month: "short",
      year: "numeric",
      hour: "2-digit",
      minute: "2-digit",
      hour12: false,
      timeZoneName: "short",
    });
    dateTimeFormatterCache.set(key, formatter);
  }
  return formatter;
}

function getTimeFormatter(timeZone: string, locale: string): Intl.DateTimeFormat {
  const key = `${locale}|${timeZone}`;
  let formatter = timeFormatterCache.get(key);
  if (!formatter) {
    formatter = new Intl.DateTimeFormat(locale, {
      timeZone,
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
      hour12: false,
      timeZoneName: "short",
    });
    timeFormatterCache.set(key, formatter);
  }
  return formatter;
}

function getIsoDateFormatter(timeZone: string): Intl.DateTimeFormat {
  let formatter = isoDateFormatterCache.get(timeZone);
  if (!formatter) {
    formatter = new Intl.DateTimeFormat("en-CA", {
      timeZone,
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
    });
    isoDateFormatterCache.set(timeZone, formatter);
  }
  return formatter;
}

function parseDateValue(value: string | Date | null | undefined): Date | null {
  if (!value) return null;
  const date = typeof value === "string" ? new Date(value) : value;
  return Number.isNaN(date.getTime()) ? null : date;
}

/**
 * Formats a date or ISO timestamp with a short timezone name derived strictly
 * from `Intl.DateTimeFormat` for the provided IANA timezone and locale.
 */
export function formatDateTime(
  value: string | Date | null | undefined,
  timeZone = "UTC",
  locale = "en-GB"
): string {
  const date = parseDateValue(value);
  if (!date) return "—";
  const safeTz = resolveSafeTimeZone(timeZone, "UTC");
  return getDateTimeFormatter(safeTz, locale).format(date);
}

/**
 * Formats a calendar date in the provided IANA timezone and locale.
 */
export function formatDate(
  value: string | Date | null | undefined,
  timeZone = "UTC",
  locale = "en-GB"
): string {
  const date = parseDateValue(value);
  if (!date) return "—";
  const safeTz = resolveSafeTimeZone(timeZone, "UTC");
  return getDateFormatter(safeTz, locale).format(date);
}

/**
 * Formats a timestamp as HH:MM:SS with dynamic timezone label (`timeZoneName: "short"`).
 */
export function formatTime(
  value: string | Date | null | undefined,
  timeZone = "UTC",
  locale = "en-GB"
): string {
  const date = parseDateValue(value);
  if (!date) return "—";
  const safeTz = resolveSafeTimeZone(timeZone, "UTC");
  return getTimeFormatter(safeTz, locale).format(date);
}

/**
 * Returns the calendar date string (`YYYY-MM-DD`) in the provided IANA timezone.
 */
export function getTodayDateString(timeZone = "UTC", now: Date = new Date()): string {
  const safeTz = resolveSafeTimeZone(timeZone, "UTC");
  return getIsoDateFormatter(safeTz).format(now);
}

/**
 * Computes whole calendar days between `referenceDateIso` (defaults to today in `timeZone`)
 * and `expiryDateIso` (`YYYY-MM-DD`). Negative values mean already expired.
 */
export function getDaysUntil(
  expiryDateIso: string | null | undefined,
  timeZone = "UTC",
  referenceDateIso?: string
): number | null {
  if (!expiryDateIso) return null;
  const datePart = expiryDateIso.slice(0, 10);
  const expMatch = datePart.match(/^(\d{4})-(\d{2})-(\d{2})$/);
  if (!expMatch) return null;

  const refStr = referenceDateIso ?? getTodayDateString(timeZone);
  const refMatch = refStr.match(/^(\d{4})-(\d{2})-(\d{2})$/);
  if (!refMatch) return null;

  const expUtc = Date.UTC(Number(expMatch[1]), Number(expMatch[2]) - 1, Number(expMatch[3]));
  const refUtc = Date.UTC(Number(refMatch[1]), Number(refMatch[2]) - 1, Number(refMatch[3]));
  return Math.round((expUtc - refUtc) / 86_400_000);
}
