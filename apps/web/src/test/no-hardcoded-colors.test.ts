import fs from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";

const SRC_ROOT = path.resolve(import.meta.dirname, "..");
const ALLOWLISTED_FILES = new Set(["lib/theme-constants.ts"]);

const ARBITRARY_HEX_RE = /\[#[0-9a-fA-F]{3,8}\]/;
const RAW_PALETTE_RE =
  /\b(?:[a-z0-9-]+:)*!?(?:bg|text|border(?:-[trblxyse])?|ring(?:-offset)?|from|to|via|divide|fill|stroke|outline|placeholder|accent)-(?:slate|gray|zinc|neutral|stone|red|green|emerald|amber|yellow|lime|orange|blue|indigo|violet|purple|fuchsia|pink|rose|sky|cyan|teal)-\d{2,3}(?:\/\d{1,3})?\b/;
const LEGACY_COLOR_RE =
  /\b(?:[a-z0-9-]+:)*!?(?:bg|text|border(?:-[trblxyse])?|divide|placeholder:text)-(?:navy(?:-light|-dark)?|royal-blue|surface(?:-hover)?|appBg|appBorder|textPrimary|textSecondary|textMuted)(?:\/\d{1,3})?\b/;
const RAW_WHITE_BLACK_RE =
  /(?:^|[\s"'`])(?!print:)(?:[a-z0-9-]+:)*!?(?:bg|text|border(?:-[trblxyse])?|ring)-(?:white|black)(?:\/\d{1,3})?(?=$|[\s"'`])/g;
const INLINE_STYLE_COLOR_RE = /style=\{\{[^}]*(?:#[0-9a-fA-F]{3,8}\b|\brgba?\(|\bhsla?\()/;

interface Violation {
  file: string;
  line: number;
  kind: string;
  match: string;
}

function scanSourceText(relFile: string, content: string): Violation[] {
  const violations: Violation[] = [];
  const lines = content.split(/\r?\n/);

  lines.forEach((line, idx) => {
    const trimmed = line.trim();
    if (trimmed.startsWith("//") || trimmed.startsWith("*")) return;

    const hexMatch = ARBITRARY_HEX_RE.exec(line);
    if (hexMatch) {
      violations.push({ file: relFile, line: idx + 1, kind: "arbitrary-hex", match: hexMatch[0] });
    }

    const paletteMatch = RAW_PALETTE_RE.exec(line);
    if (paletteMatch) {
      violations.push({
        file: relFile,
        line: idx + 1,
        kind: "raw-palette",
        match: paletteMatch[0],
      });
    }

    const legacyMatch = LEGACY_COLOR_RE.exec(line);
    if (legacyMatch) {
      violations.push({
        file: relFile,
        line: idx + 1,
        kind: "legacy-color",
        match: legacyMatch[0],
      });
    }

    RAW_WHITE_BLACK_RE.lastIndex = 0;
    let wb: RegExpExecArray | null;
    while ((wb = RAW_WHITE_BLACK_RE.exec(line)) !== null) {
      const token = wb[0].trim().replace(/^["'`]|["'`]$/g, "");
      if (!token.startsWith("print:")) {
        violations.push({ file: relFile, line: idx + 1, kind: "raw-white-black", match: token });
      }
    }

    const styleMatch = INLINE_STYLE_COLOR_RE.exec(line);
    if (styleMatch) {
      violations.push({
        file: relFile,
        line: idx + 1,
        kind: "inline-style-color",
        match: styleMatch[0],
      });
    }
  });

  return violations;
}

function walkSourceFiles(dir: string): string[] {
  const out: string[] = [];
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      out.push(...walkSourceFiles(full));
    } else if (/\.(ts|tsx|css)$/.test(entry.name)) {
      out.push(full);
    }
  }
  return out;
}

describe("P2-26 no-hardcoded-colors static guard", () => {
  it("self-test catches hex, palette, legacy, raw white/black, and inline style colors while allowing print:", () => {
    const sampleHex = ["bg", `[${"#"}2A5BDB]`].join("-");
    const samplePalette = ["text", "emerald", "700"].join("-");
    const sampleLegacy = ["border", "appBorder"].join("-");
    const sampleWhite = ["bg", "white"].join("-");
    const samplePrint = `print:${sampleWhite}`;
    const stylePrefix = "style={{";
    const sampleStyle = `${stylePrefix} color: "${"#"}102C54" }}`;

    const hits = scanSourceText(
      "synthetic.tsx",
      [
        `<div className="${sampleHex} ${samplePalette} ${sampleLegacy} ${sampleWhite}" />`,
        `<div className="${samplePrint}" />`,
        `<div ${sampleStyle} />`,
      ].join("\n")
    );

    const kinds = hits.map((h) => h.kind);
    expect(kinds).toContain("arbitrary-hex");
    expect(kinds).toContain("raw-palette");
    expect(kinds).toContain("legacy-color");
    expect(kinds).toContain("raw-white-black");
    expect(kinds).toContain("inline-style-color");
    expect(hits.some((h) => h.match.includes("print:"))).toBe(false);
  });

  it("finds zero hardcoded colors, raw palettes, legacy aliases, or non-print white/black classes in apps/web/src", () => {
    const violations: Violation[] = [];
    for (const fullPath of walkSourceFiles(SRC_ROOT)) {
      const rel = path.relative(SRC_ROOT, fullPath).replace(/\\/g, "/");
      if (ALLOWLISTED_FILES.has(rel)) continue;
      const content = fs.readFileSync(fullPath, "utf8");
      violations.push(...scanSourceText(rel, content));
    }

    expect(violations).toEqual([]);
  });
});
