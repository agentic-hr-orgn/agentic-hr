"use client";

import { useMemo } from "react";
import { useCurrentUser } from "@/hooks/use-current-user";
import { useHydrated } from "@/hooks/use-hydrated";
import {
  formatDate,
  formatDateTime,
  formatTime,
  getDaysUntil,
  getTodayDateString,
  resolveIntlLocale,
  resolveSafeTimeZone,
} from "@/lib/format";

export interface TenantFormatters {
  timeZone: string;
  locale: string;
  formatDateTime: (value: string | Date | null | undefined) => string;
  formatDate: (value: string | Date | null | undefined) => string;
  formatTime: (value: string | Date | null | undefined) => string;
  getTodayDateString: (now?: Date) => string;
  getDaysUntil: (
    expiryDateIso: string | null | undefined,
    referenceDateIso?: string
  ) => number | null;
}

/**
 * Binds pure Intl date/time formatters to the authenticated tenant's timezone and locale.
 * Unhydrated, loading, or unauthenticated shells deterministically render in `"UTC"` (`"en-GB"`)
 * with an explicit `"UTC"` label so SSR and initial hydration output always match.
 */
export function useFormatters(): TenantFormatters {
  const hydrated = useHydrated();
  const { data: currentUser } = useCurrentUser();

  const timeZone =
    hydrated && currentUser
      ? resolveSafeTimeZone(currentUser.tenant_timezone, "Asia/Karachi")
      : "UTC";
  const locale = hydrated && currentUser ? resolveIntlLocale(currentUser.ui_locale) : "en-GB";

  return useMemo<TenantFormatters>(
    () => ({
      timeZone,
      locale,
      formatDateTime: (value) => formatDateTime(value, timeZone, locale),
      formatDate: (value) => formatDate(value, timeZone, locale),
      formatTime: (value) => formatTime(value, timeZone, locale),
      getTodayDateString: (now?: Date) => getTodayDateString(timeZone, now),
      getDaysUntil: (expiryDateIso, referenceDateIso) =>
        getDaysUntil(expiryDateIso, timeZone, referenceDateIso),
    }),
    [timeZone, locale]
  );
}
