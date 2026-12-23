import fs from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";
import { CLERK_THEME_VARIABLES, THEME_HSL_TOKENS, hslTripletToHex } from "@/lib/theme-constants";

const THEME_CSS_PATH = path.resolve(
  import.meta.dirname,
  "../../../../packages/ui/src/styles/theme.css"
);

const REQUIRED_HSL_TOKENS = [
  "background",
  "foreground",
  "card",
  "card-foreground",
  "popover",
  "popover-foreground",
  "primary",
  "primary-foreground",
  "primary-hover",
  "secondary",
  "secondary-foreground",
  "muted",
  "muted-foreground",
  "accent",
  "accent-foreground",
  "destructive",
  "destructive-foreground",
  "success",
  "success-foreground",
  "warning",
  "warning-foreground",
  "info",
  "info-foreground",
  "border",
  "input",
  "ring",
  "sidebar",
  "sidebar-foreground",
  "sidebar-border",
] as const;

const REQUIRED_NON_COLOR_TOKENS = [
  "radius",
  "glow",
  "glow-strong",
  "gradient-brand",
  "shadow-card",
  "shadow-button",
] as const;

interface ParsedBlock {
  colorScheme: string | null;
  vars: Record<string, string>;
}

function extractRuleBlock(css: string, selector: string): ParsedBlock {
  const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const match = new RegExp(`(?:^|\\n)\\s*${escaped}\\s*\\{([\\s\\S]*?)\\n\\}`, "m").exec(css);
  if (!match) {
    return { colorScheme: null, vars: {} };
  }
  const body = match[1];
  const colorSchemeMatch = /color-scheme\s*:\s*([^;]+);/i.exec(body);
  const vars: Record<string, string> = {};
  const varRegex = /--([a-z0-9-]+)\s*:\s*([^;]+);/gi;
  let vm: RegExpExecArray | null;
  while ((vm = varRegex.exec(body)) !== null) {
    vars[vm[1]] = vm[2].trim();
  }
  return {
    colorScheme: colorSchemeMatch ? colorSchemeMatch[1].trim().toLowerCase() : null,
    vars,
  };
}

function hslTripletToRgb(triplet: string): [number, number, number] {
  const m = /^(\d+(?:\.\d+)?)\s+(\d+(?:\.\d+)?)%\s+(\d+(?:\.\d+)?)%$/.exec(triplet.trim());
  if (!m) {
    throw new Error(`Invalid bare HSL channel triplet: "${triplet}"`);
  }
  const h = Number(m[1]);
  const s = Number(m[2]) / 100;
  const l = Number(m[3]) / 100;
  const k = (n: number) => (n + h / 30) % 12;
  const a = s * Math.min(l, 1 - l);
  const f = (n: number) => l - a * Math.max(-1, Math.min(k(n) - 3, Math.min(9 - k(n), 1)));
  return [Math.round(255 * f(0)), Math.round(255 * f(8)), Math.round(255 * f(4))];
}

function relativeLuminance([r, g, b]: [number, number, number]): number {
  const channels = [r, g, b].map((c) => {
    const v = c / 255;
    return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4);
  });
  return channels[0] * 0.2126 + channels[1] * 0.7152 + channels[2] * 0.0722;
}

function contrastRatio(fgTriplet: string, bgTriplet: string): number {
  const l1 = relativeLuminance(hslTripletToRgb(fgTriplet));
  const l2 = relativeLuminance(hslTripletToRgb(bgTriplet));
  return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
}

describe("P2-26 design-tokens.css WCAG AA/AAA & theme-constants parity", () => {
  const css = fs.readFileSync(THEME_CSS_PATH, "utf8");
  const lightBlock = extractRuleBlock(css, ":root");
  const darkBlock = extractRuleBlock(css, '[data-theme="dark"]');

  it('declares color-scheme light on :root and dark on [data-theme="dark"] with zero legacy --color-* vars', () => {
    expect(lightBlock.colorScheme).toBe("light");
    expect(darkBlock.colorScheme).toBe("dark");
    expect(css).not.toMatch(/--color-/);
  });

  it("defines all 29 bare HSL triplets and 6 non-color tokens in both themes", () => {
    for (const token of REQUIRED_HSL_TOKENS) {
      expect(lightBlock.vars[token], `light --${token}`).toMatch(/^\d+\s+\d+%\s+\d+%$/);
      expect(darkBlock.vars[token], `dark --${token}`).toMatch(/^\d+\s+\d+%\s+\d+%$/);
    }
    for (const token of REQUIRED_NON_COLOR_TOKENS) {
      expect(lightBlock.vars[token], `light --${token}`).toBeTruthy();
      expect(darkBlock.vars[token], `dark --${token}`).toBeTruthy();
    }
  });

  it("includes forced-colors, prefers-reduced-motion, and print media guards", () => {
    expect(css).toContain("@media (forced-colors: active)");
    expect(css).toContain("Highlight");
    expect(css).toContain("@media (prefers-reduced-motion: reduce)");
    expect(css).toContain("@media print");
  });

  it.each([
    ["light", lightBlock],
    ["dark", darkBlock],
  ] as const)("passes all 38 WCAG 2.1 contrast checks for %s theme", (_name, block) => {
    const v = block.vars;
    const checks: Array<{ label: string; fg: string; bg: string; min: number }> = [];

    for (const fg of ["foreground", "card-foreground", "popover-foreground", "muted-foreground"]) {
      for (const bg of ["background", "card", "secondary"]) {
        checks.push({ label: `${fg} on ${bg}`, fg: v[fg], bg: v[bg], min: 4.5 });
      }
    }

    for (const fill of [
      "card",
      "popover",
      "primary",
      "secondary",
      "muted",
      "accent",
      "destructive",
      "success",
      "warning",
      "info",
      "sidebar",
    ]) {
      checks.push({
        label: `${fill}-foreground on ${fill}`,
        fg: v[`${fill}-foreground`],
        bg: v[fill],
        min: fill === "sidebar" ? 7.0 : 4.5,
      });
    }

    checks.push({
      label: "primary-foreground on primary-hover",
      fg: v["primary-foreground"],
      bg: v["primary-hover"],
      min: 4.5,
    });

    for (const status of ["primary", "destructive", "success", "warning", "info"]) {
      for (const bg of ["background", "card"]) {
        checks.push({ label: `${status} on ${bg}`, fg: v[status], bg: v[bg], min: 4.5 });
      }
    }

    for (const ui of ["input", "ring"]) {
      for (const bg of ["background", "card", "secondary"]) {
        checks.push({ label: `${ui} on ${bg}`, fg: v[ui], bg: v[bg], min: 3.0 });
      }
    }

    for (const c of checks) {
      const ratio = contrastRatio(c.fg, c.bg);
      expect(ratio, `${c.label}: ${ratio.toFixed(2)}:1 < ${c.min}:1`).toBeGreaterThanOrEqual(c.min);
    }
  });

  it("keeps theme-constants.ts and CLERK_THEME_VARIABLES strictly equal to theme.css", () => {
    for (const theme of ["light", "dark"] as const) {
      const cssVars = theme === "light" ? lightBlock.vars : darkBlock.vars;
      const tsVars = THEME_HSL_TOKENS[theme];
      for (const token of REQUIRED_HSL_TOKENS) {
        expect(tsVars[token], `${theme} TS --${token}`).toBe(cssVars[token]);
      }

      const clerkVars = CLERK_THEME_VARIABLES[theme];
      expect(clerkVars.colorPrimary).toBe(hslTripletToHex(cssVars.primary));
      expect(clerkVars.colorText).toBe(hslTripletToHex(cssVars.foreground));
      expect(clerkVars.colorTextSecondary).toBe(hslTripletToHex(cssVars["muted-foreground"]));
      expect(clerkVars.colorBackground).toBe(hslTripletToHex(cssVars.card));
      expect(clerkVars.colorInputBackground).toBe(hslTripletToHex(cssVars.card));
      expect(clerkVars.colorInputText).toBe(hslTripletToHex(cssVars.foreground));
      expect(clerkVars.colorDanger).toBe(hslTripletToHex(cssVars.destructive));
      expect(clerkVars.colorSuccess).toBe(hslTripletToHex(cssVars.success));
      expect(clerkVars.colorWarning).toBe(hslTripletToHex(cssVars.warning));
      expect(clerkVars.borderRadius).toBe(cssVars.radius);
    }
  });
});
