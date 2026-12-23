export type Theme = "light" | "dark";

export const THEME_COOKIE_NAME = "ah_theme";
export const THEME_COOKIE_MAX_AGE = 31536000;
export const DEFAULT_THEME: Theme = "light";

const DEFAULT_DEV_CLERK_KEY = "pk_test_c2luY2VyZS1lc2NhcmdvdC05NTkuY2xlcmsuYWNjb3VudHMuZGV2JA";

/**
 * Parses the server-readable `ah_theme` cookie strictly.
 * Missing, empty, or unknown values always fail safe to `"light"`.
 */
export function parseThemeCookie(raw: string | undefined | null): Theme {
  return raw === "dark" ? "dark" : "light";
}

/**
 * Serializes the `ah_theme` cookie with `SameSite=Lax` and a 1-year `Max-Age`.
 * Adds `Secure` automatically when serving over HTTPS or in production.
 */
export function serializeThemeCookie(theme: Theme, options?: { secure?: boolean }): string {
  const isSecure =
    options?.secure ??
    (typeof window !== "undefined"
      ? window.location.protocol === "https:"
      : process.env.NODE_ENV === "production");
  const attributes = [
    `${THEME_COOKIE_NAME}=${theme}`,
    "Path=/",
    `Max-Age=${THEME_COOKIE_MAX_AGE}`,
    "SameSite=Lax",
  ];
  if (isSecure) {
    attributes.push("Secure");
  }
  return attributes.join("; ");
}

/**
 * Production-safe Clerk publishable key resolution matching `apps/web/next.config.mjs`.
 * Never falls back to the synthetic `pk_test_` dev key when `NODE_ENV === "production"`.
 */
export function resolveClerkPublishableKey(
  env: Readonly<{ NODE_ENV?: string; NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY?: string }>
): string | undefined {
  const configured = env.NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY?.trim();
  if (configured) {
    return configured;
  }
  return env.NODE_ENV !== "production" ? DEFAULT_DEV_CLERK_KEY : undefined;
}
