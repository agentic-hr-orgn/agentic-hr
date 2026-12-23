/**
 * Single TypeScript mirror of `packages/ui/src/styles/theme.css`.
 * Strictly verified 1:1 against theme.css by `src/test/design-tokens.test.ts`.
 * Allowlisted in ESLint and `no-hardcoded-colors.test.ts` solely for Clerk appearance API hex values.
 */

export const THEME_HSL_TOKENS = {
  light: {
    background: "228 56% 98%",
    foreground: "215 68% 20%",
    card: "0 0% 100%",
    "card-foreground": "215 68% 20%",
    popover: "0 0% 100%",
    "popover-foreground": "215 68% 20%",
    primary: "223 71% 51%",
    "primary-foreground": "0 0% 100%",
    "primary-hover": "223 71% 45%",
    secondary: "216 42% 95%",
    "secondary-foreground": "215 68% 20%",
    muted: "216 42% 95%",
    "muted-foreground": "216 24% 38%",
    accent: "215 53% 93%",
    "accent-foreground": "215 68% 20%",
    destructive: "0 74% 45%",
    "destructive-foreground": "0 0% 100%",
    success: "163 94% 24%",
    "success-foreground": "0 0% 100%",
    warning: "23 83% 31%",
    "warning-foreground": "0 0% 100%",
    info: "224 76% 48%",
    "info-foreground": "0 0% 100%",
    border: "218 33% 91%",
    input: "216 19% 51%",
    ring: "223 71% 51%",
    sidebar: "215 68% 20%",
    "sidebar-foreground": "216 56% 96%",
    "sidebar-border": "215 57% 27%",
  },
  dark: {
    background: "221 53% 9%",
    foreground: "216 56% 96%",
    card: "221 50% 13%",
    "card-foreground": "216 56% 96%",
    popover: "221 50% 13%",
    "popover-foreground": "216 56% 96%",
    primary: "220 100% 69%",
    "primary-foreground": "219 69% 9%",
    "primary-hover": "219 100% 74%",
    secondary: "220 47% 18%",
    "secondary-foreground": "216 56% 96%",
    muted: "220 47% 18%",
    "muted-foreground": "216 33% 72%",
    accent: "220 46% 23%",
    "accent-foreground": "216 56% 96%",
    destructive: "0 91% 71%",
    "destructive-foreground": "0 68% 7%",
    success: "158 64% 52%",
    "success-foreground": "159 79% 6%",
    warning: "43 96% 56%",
    "warning-foreground": "35 87% 6%",
    info: "213 94% 68%",
    "info-foreground": "214 74% 9%",
    border: "220 44% 28%",
    input: "218 28% 55%",
    ring: "220 100% 69%",
    sidebar: "222 56% 7%",
    "sidebar-foreground": "216 56% 96%",
    "sidebar-border": "220 48% 20%",
  },
} as const;

export const THEME_RADIUS = "0.625rem";

export function hslTripletToHex(triplet: string): string {
  const match = /^(\d+(?:\.\d+)?)\s+(\d+(?:\.\d+)?)%\s+(\d+(?:\.\d+)?)%$/.exec(triplet.trim());
  if (!match) {
    throw new Error(`Invalid HSL channel triplet: "${triplet}"`);
  }
  const h = Number(match[1]);
  const s = Number(match[2]) / 100;
  const l = Number(match[3]) / 100;
  const k = (n: number) => (n + h / 30) % 12;
  const a = s * Math.min(l, 1 - l);
  const f = (n: number) => l - a * Math.max(-1, Math.min(k(n) - 3, Math.min(9 - k(n), 1)));
  const toHex = (value: number) =>
    Math.round(255 * value)
      .toString(16)
      .padStart(2, "0")
      .toUpperCase();
  return `#${toHex(f(0))}${toHex(f(8))}${toHex(f(4))}`;
}

function buildClerkVariables(theme: "light" | "dark") {
  const tokens = THEME_HSL_TOKENS[theme];
  return {
    colorPrimary: hslTripletToHex(tokens.primary),
    colorText: hslTripletToHex(tokens.foreground),
    colorTextSecondary: hslTripletToHex(tokens["muted-foreground"]),
    colorBackground: hslTripletToHex(tokens.card),
    colorInputBackground: hslTripletToHex(tokens.card),
    colorInputText: hslTripletToHex(tokens.foreground),
    colorDanger: hslTripletToHex(tokens.destructive),
    colorSuccess: hslTripletToHex(tokens.success),
    colorWarning: hslTripletToHex(tokens.warning),
    borderRadius: THEME_RADIUS,
  };
}

export const CLERK_THEME_VARIABLES = {
  light: buildClerkVariables("light"),
  dark: buildClerkVariables("dark"),
} as const;
