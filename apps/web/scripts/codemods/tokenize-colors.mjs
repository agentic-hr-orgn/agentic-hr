#!/usr/bin/env node
/**
 * Mechanical color tokenization codemod (P2-26).
 *
 * Usage:
 *   node apps/web/scripts/codemods/tokenize-colors.mjs          # dry run (default)
 *   node apps/web/scripts/codemods/tokenize-colors.mjs --write  # apply changes
 *
 * Rules:
 * - Rewrites ONLY color utility tokens inside JSX class strings (`className=...`,
 *   string literals & template quasis inside `className={...}`, and `appearance.elements`).
 * - Preserves `print:bg-white`, `rounded-*`, `shadow-*`, and every non-color utility verbatim.
 * - Context-pairs `text-white` / `hover:text-white` and dark brand containers (`sidebar.tsx`,
 *   `.hero-section` in `(dashboard)/page.tsx`, `bg-secondary` monospace blocks).
 * - Fails closed (exit 1) when any forbidden hex, raw palette shade, legacy color alias,
 *   or non-`print:` white/black token remains unmapped.
 */

import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const FORBIDDEN_TOKEN_RE =
  /^(?:[a-z0-9-]+:)*!?(?:(?:bg|text|border(?:-[trblxyse])?|ring(?:-offset)?|from|to|via|divide|fill|stroke|outline|placeholder|accent)-(?:\[#[0-9A-Fa-f]{3,8}\]|(?:slate|gray|zinc|neutral|stone|red|green|emerald|amber|yellow|lime|orange|blue|indigo|violet|purple|fuchsia|pink|rose|sky|cyan|teal)-\d{2,3}|white|black|navy(?:-light|-dark)?|royal-blue|surface(?:-hover)?|appBg|appBorder|textPrimary|textSecondary|textMuted)(?:\/\d{1,3})?)$/;

const ALLOWLISTED_FILES = new Set(["apps/web/src/lib/theme-constants.ts"]);

/**
 * Exact 1:1 token replacements (ordered/checked before family rules).
 * Values may be a string (replacement token(s)) or null to preserve unchanged.
 */
const EXACT_MAP = new Map([
  // Preserve print:
  ["print:bg-white", "print:bg-white"],
  ["print:text-black", "print:text-black"],

  // Primary hex & legacy aliases
  ["text-[#2A5BDB]", "text-primary"],
  ["hover:text-[#2A5BDB]", "hover:text-primary"],
  ["group-hover:text-[#2A5BDB]", "group-hover:text-primary"],
  ["bg-[#2A5BDB]", "bg-primary"],
  ["bg-[#2A5BDB]/5", "bg-primary/5"],
  ["bg-[#2A5BDB]/10", "bg-primary/10"],
  ["bg-[#2A5BDB]/20", "bg-primary/20"],
  ["hover:bg-[#2A5BDB]/10", "hover:bg-primary/10"],
  ["border-[#2A5BDB]", "border-primary"],
  ["border-[#2A5BDB]/20", "border-primary/20"],
  ["border-[#2A5BDB]/30", "border-primary/30"],
  ["border-[#2A5BDB]/40", "border-primary/40"],
  ["border-l-[#2A5BDB]", "border-l-primary"],
  ["focus:border-[#2A5BDB]", "focus:border-primary"],
  ["hover:border-[#2A5BDB]", "hover:border-primary"],
  ["hover:border-[#2A5BDB]/50", "hover:border-primary/50"],
  ["hover:border-[#2A5BDB]/60", "hover:border-primary/60"],
  ["focus:ring-[#2A5BDB]/20", "focus:ring-ring/20"],
  ["ring-[#2A5BDB]/30", "ring-ring/30"],
  ["focus-visible:outline-[#2A5BDB]", "focus-visible:outline-ring"],
  ["accent-[#2A5BDB]", "accent-primary"],
  ["file:bg-[#2A5BDB]/10", "file:bg-primary/10"],
  ["file:text-[#2A5BDB]", "file:text-primary"],
  ["hover:file:bg-[#2A5BDB]/20", "hover:file:bg-primary/20"],

  ["text-royal-blue", "text-primary"],
  ["bg-royal-blue", "bg-primary"],
  ["bg-royal-blue/5", "bg-primary/5"],
  ["border-royal-blue", "border-primary"],
  ["focus:border-royal-blue", "focus:border-primary"],
  ["border-royal-blue/20", "border-primary/20"],
  ["border-royal-blue/30", "border-primary/30"],

  // Background / Surface / Ink legacy aliases & hexes
  ["bg-[#F8F9FD]", "bg-background"],
  ["bg-[#F8F9FD]/60", "bg-background/60"],
  ["hover:bg-[#F8F9FD]", "hover:bg-muted"],
  ["hover:bg-[#F8F9FD]/60", "hover:bg-muted/60"],
  ["bg-appBg", "bg-background"],
  ["bg-surface", "bg-card"],
  ["hover:bg-surface-hover", "hover:bg-muted"],
  ["bg-white", "bg-card"],
  ["hover:bg-white", "hover:bg-card"],
  ["bg-white/70", "bg-card/80"],
  ["border-white/30", "border-sidebar-border"],

  ["text-[#102C54]", "text-foreground"],
  ["hover:text-[#102C54]", "hover:text-foreground"],
  ["text-textPrimary", "text-foreground"],
  ["hover:text-textPrimary", "hover:text-foreground"],
  ["text-navy", "text-foreground"],
  ["text-textSecondary", "text-muted-foreground"],
  ["text-textMuted", "text-muted-foreground"],
  ["placeholder:text-textMuted", "placeholder:text-muted-foreground"],

  ["border-appBorder", "border-border"],
  ["border-appBorder/60", "border-border/60"],
  ["border-appBorder/70", "border-border/70"],
  ["hover:border-appBorder", "hover:border-border"],
  ["divide-appBorder", "divide-border"],
  ["divide-appBorder/60", "divide-border/60"],

  // Navy structural tokens (default mapping; context rules below override monospace & CTA hovers)
  ["bg-[#102C54]/5", "bg-muted"],
  ["bg-[#102C54]/10", "bg-muted"],
  ["bg-[#102C54]/50", "bg-sidebar/50"],
  ["bg-navy/60", "bg-sidebar/60"],
  ["bg-slate-950/50", "bg-sidebar/50"],
  ["border-[#102C54]", "border-foreground"],
  ["hover:border-[#102C54]/50", "hover:border-foreground/50"],
  ["bg-navy-light", "bg-sidebar-border"],
  ["hover:bg-navy-light", "hover:bg-sidebar-border"],
  ["border-navy-light", "border-sidebar-border"],
  ["border-navy-light/30", "border-sidebar-border/30"],
  ["border-navy-light/40", "border-sidebar-border/40"],
  ["bg-navy-dark/40", "bg-sidebar"],
  ["bg-navy-dark/60", "bg-sidebar"],

  // Primary CTA hover defaults (when standalone or paired with bg-primary)
  ["hover:bg-[#102C54]", "hover:bg-primary-hover"],
  ["hover:bg-navy", "hover:bg-primary-hover"],
  ["hover:bg-blue-700", "hover:bg-primary-hover"],

  // Slate / Gray neutral ramp
  ["border-slate-100", "border-border"],
  ["border-slate-200", "border-border"],
  ["border-slate-300", "border-input"],
  ["hover:border-slate-300", "hover:border-input"],
  ["bg-slate-50", "bg-muted"],
  ["bg-slate-50/50", "bg-muted/50"],
  ["bg-slate-50/80", "bg-muted/80"],
  ["hover:bg-slate-50", "hover:bg-muted"],
  ["hover:bg-slate-50/50", "hover:bg-muted/50"],
  ["disabled:bg-slate-50", "disabled:bg-muted"],
  ["bg-slate-100", "bg-muted"],
  ["bg-slate-100/70", "bg-muted/70"],
  ["hover:bg-slate-100", "hover:bg-muted"],
  ["disabled:bg-slate-100", "disabled:bg-muted"],
  ["bg-slate-200", "bg-secondary"],
  ["hover:bg-slate-200", "hover:bg-accent"],
  ["hover:bg-slate-200/70", "hover:bg-accent/70"],
  ["bg-slate-400", "bg-primary/50"],
  ["disabled:bg-slate-300", "disabled:bg-primary/40"],
  ["text-slate-900", "text-foreground"],
  ["hover:text-slate-900", "hover:text-foreground"],
  ["text-slate-800", "text-foreground"],
  ["text-slate-700", "text-muted-foreground"],
  ["text-slate-600", "text-muted-foreground"],
  ["text-slate-500", "text-muted-foreground"],
  ["text-slate-400", "text-muted-foreground"],
  ["text-gray-400", "text-muted-foreground"],
  ["placeholder:text-slate-400", "placeholder:text-muted-foreground"],
  ["text-slate-300", "text-muted-foreground/60"],
  ["text-slate-200", "text-sidebar-foreground/90"],
  ["text-slate-100", "text-foreground"],

  // Blue 100 timestamp inside primary chat bubble
  ["text-blue-100", "text-primary-foreground/80"],

  // Destructive (rose / red)
  ["bg-rose-50", "bg-destructive/10"],
  ["bg-rose-50/40", "bg-destructive/10"],
  ["bg-rose-50/60", "bg-destructive/10"],
  ["bg-rose-50/70", "bg-destructive/10"],
  ["hover:bg-rose-50", "hover:bg-destructive/10"],
  ["hover:bg-rose-100", "hover:bg-destructive/15"],
  ["bg-rose-600", "bg-destructive"],
  ["bg-rose-700", "bg-destructive"],
  ["hover:bg-rose-700", "hover:bg-destructive/90"],
  ["border-rose-200", "border-destructive/30"],
  ["border-rose-300", "border-destructive/30"],
  ["border-rose-500", "border-destructive"],
  ["border-l-rose-500", "border-l-destructive"],
  ["text-rose-500", "text-destructive"],
  ["text-rose-600", "text-destructive"],
  ["text-rose-700", "text-destructive"],
  ["hover:text-rose-700", "hover:text-destructive"],
  ["text-rose-800", "text-destructive"],
  ["hover:text-rose-800", "hover:text-destructive"],
  ["text-rose-900", "text-destructive"],
  ["hover:text-rose-900", "hover:text-destructive"],
  ["text-rose-950", "text-destructive"],
  ["bg-red-50", "bg-destructive/10"],
  ["hover:bg-red-100", "hover:bg-destructive/15"],
  ["border-red-200", "border-destructive/30"],
  ["border-red-400", "border-destructive"],
  ["text-red-600", "text-destructive"],
  ["text-red-700", "text-destructive"],

  // Success (emerald)
  ["bg-emerald-50", "bg-success/10"],
  ["bg-emerald-50/30", "bg-success/10"],
  ["bg-emerald-50/40", "bg-success/10"],
  ["bg-emerald-50/50", "bg-success/10"],
  ["bg-emerald-50/60", "bg-success/10"],
  ["bg-emerald-50/70", "bg-success/10"],
  ["hover:bg-emerald-50/80", "hover:bg-success/15"],
  ["bg-emerald-100", "bg-success/15"],
  ["bg-emerald-500/20", "bg-success"],
  ["bg-emerald-600", "bg-success"],
  ["bg-emerald-700", "bg-success"],
  ["hover:bg-emerald-700", "hover:bg-success/90"],
  ["border-emerald-200", "border-success/30"],
  ["border-emerald-300", "border-success/30"],
  ["border-emerald-400/40", "border-success"],
  ["border-emerald-500", "border-success"],
  ["border-l-emerald-500", "border-l-success"],
  ["text-emerald-200", "text-success-foreground"],
  ["text-emerald-400", "text-success"],
  ["text-emerald-600", "text-success"],
  ["text-emerald-700", "text-success"],
  ["text-emerald-800", "text-success"],
  ["hover:text-emerald-800", "hover:text-success"],
  ["text-emerald-900", "text-success"],
  ["hover:text-emerald-900", "hover:text-success"],
  ["text-emerald-950", "text-success"],

  // Warning (amber / orange)
  ["bg-amber-50", "bg-warning/10"],
  ["bg-amber-50/40", "bg-warning/10"],
  ["bg-amber-50/50", "bg-warning/10"],
  ["bg-amber-50/60", "bg-warning/10"],
  ["bg-amber-50/70", "bg-warning/10"],
  ["bg-amber-50/80", "bg-warning/10"],
  ["bg-amber-50/90", "bg-warning/10"],
  ["bg-amber-100", "bg-warning/15"],
  ["hover:bg-amber-100", "hover:bg-warning/15"],
  ["bg-amber-400/20", "bg-warning"],
  ["bg-amber-500/10", "bg-warning/10"],
  ["bg-amber-500", "bg-warning"],
  ["bg-amber-600", "bg-warning"],
  ["hover:bg-amber-600", "hover:bg-warning/90"],
  ["hover:bg-amber-700", "hover:bg-warning/90"],
  ["border-amber-200", "border-warning/30"],
  ["border-amber-300", "border-warning/30"],
  ["border-amber-300/30", "border-warning"],
  ["border-amber-500/30", "border-warning/30"],
  ["border-l-amber-500", "border-l-warning"],
  ["text-amber-200", "text-warning-foreground"],
  ["text-amber-300", "text-sidebar-foreground"],
  ["text-amber-500", "text-warning"],
  ["text-amber-600", "text-warning"],
  ["text-amber-700", "text-warning"],
  ["text-amber-800", "text-warning"],
  ["text-amber-900", "text-warning"],
  ["text-amber-950", "text-warning"],
  ["accent-amber-600", "accent-warning"],
  ["bg-orange-50", "bg-warning/10"],
  ["text-orange-600", "text-warning"],
  ["border-l-orange-500", "border-l-warning"],

  // Info (blue / indigo / purple)
  ["bg-blue-50", "bg-info/10"],
  ["bg-blue-50/40", "bg-info/10"],
  ["bg-blue-50/50", "bg-info/10"],
  ["bg-blue-50/60", "bg-info/10"],
  ["bg-blue-50/70", "bg-info/10"],
  ["hover:bg-blue-50", "hover:bg-info/10"],
  ["hover:bg-blue-100/60", "hover:bg-info/15"],
  ["hover:bg-blue-100/70", "hover:bg-info/15"],
  ["border-blue-200", "border-info/30"],
  ["border-blue-400", "border-info"],
  ["text-blue-700", "text-info"],
  ["bg-indigo-50", "bg-info/10"],
  ["border-indigo-200", "border-info/30"],
  ["text-indigo-800", "text-info"],
  ["bg-purple-50", "bg-info/10"],
  ["border-purple-200", "border-info/30"],
  ["text-purple-700", "text-info"],
]);

/**
 * Determine foreground token to pair with `text-white` or `hover:text-white`.
 */
function inferForegroundForWhite(classChunk, relPath, enclosingLine) {
  const ctx = `${classChunk} ${enclosingLine}`;
  if (relPath.endsWith("sidebar.tsx") && ctx.includes("bg-white/20")) {
    return "text-primary-foreground";
  }
  if (
    ctx.includes("bg-white/20") &&
    !ctx.includes("hero-section") &&
    !ctx.includes("border-white/30")
  ) {
    return "text-primary-foreground";
  }
  if (ctx.includes("hero-section") || ctx.includes("border-white/30")) {
    return "text-sidebar-foreground";
  }
  if (/(?:^|\s)bg-(?:emerald)-(?:600|700)(?=\s|$)/.test(ctx)) {
    return "text-success-foreground";
  }
  if (/(?:^|\s)bg-(?:amber)-(?:500|600)(?=\s|$)/.test(ctx)) {
    return "text-warning-foreground";
  }
  if (/(?:^|\s)bg-(?:rose|red)-(?:600|700)(?=\s|$)/.test(ctx)) {
    return "text-destructive-foreground";
  }
  if (/(?:^|\s)bg-(?:primary|royal-blue|\[#2A5BDB\])(?=\s|$)/.test(ctx)) {
    return "text-primary-foreground";
  }
  if (/(?:^|\s)bg-(?:navy|\[#102C54\]|sidebar)(?=\s|$)/.test(ctx)) {
    return "text-sidebar-foreground";
  }
  if (relPath.endsWith("sidebar.tsx")) {
    return "text-sidebar-foreground";
  }
  if (ctx.includes("cursor-pointer bg-")) {
    return "text-primary-foreground";
  }
  // Multi-line button/label ternary where fill is on the next line (e.g., file upload labels)
  return "text-primary-foreground";
}

function rewriteToken(token, classChunk, relPath, enclosingLine, fullSource, offset) {
  if (token === "print:bg-white" || token === "print:text-black") {
    return token;
  }

  // Context-sensitive dark sidebar tokens
  if (relPath.endsWith("components/layout/sidebar.tsx")) {
    if (token === "text-slate-200") return "text-sidebar-foreground/90";
    if (token === "text-slate-300") return "text-sidebar-foreground/80";
    if (token === "text-slate-400") return "text-sidebar-foreground/75";
    if (token === "text-emerald-400") return "text-sidebar-foreground/80";
    if (token === "text-amber-300") return "text-sidebar-foreground";
    if (token === "hover:text-white") return "hover:text-sidebar-foreground";
    if (token === "bg-white/20") return "bg-primary-foreground/15";
    if (token === "bg-navy") return "bg-sidebar";
    if (token === "hover:bg-navy-light") return "hover:bg-sidebar-border";
    if (token === "bg-navy-light") return "bg-sidebar-border";
  }

  // Context-sensitive hero-section badge/text
  if (relPath.endsWith("app/(dashboard)/page.tsx")) {
    if (token === "bg-white/20") return "bg-sidebar-foreground/15";
    if (token === "border-white/30") return "border-sidebar-border";
    if (token === "text-slate-200") return "text-sidebar-foreground/90";
    if (token === "text-white" && enclosingLine.includes("hero-section")) {
      return "text-sidebar-foreground";
    }
    if (token === "text-white" && enclosingLine.includes("bg-white/20")) {
      return "text-sidebar-foreground";
    }
    if (token === "bg-navy" && enclosingLine.includes("font-mono")) {
      return "bg-secondary";
    }
  }

  // Monospace terminal block in assessments page
  if (relPath.endsWith("app/(dashboard)/assessments/page.tsx")) {
    if (token === "bg-navy" && enclosingLine.includes("font-mono")) {
      return "bg-secondary";
    }
  }

  // Secondary dark button: `bg-[#102C54] text-white hover:bg-[#2A5BDB]`
  const isDarkBg = /(?:^|\s)bg-(?:\[#102C54\]|navy|sidebar)(?=\s|$)/.test(classChunk);
  if (token === "bg-[#102C54]" || token === "bg-navy") {
    return "bg-sidebar";
  }
  if (token === "hover:bg-[#2A5BDB]") {
    if (isDarkBg) {
      return "hover:bg-primary hover:text-primary-foreground";
    }
    return "hover:bg-primary";
  }

  if (token === "bg-white/20") {
    return "bg-primary-foreground/15";
  }

  if (token === "text-white") {
    // Check nearby lines (e.g., multi-line template literal where bg-[#2A5BDB] is on the next line)
    const snippet = fullSource.slice(
      Math.max(0, offset - 120),
      Math.min(fullSource.length, offset + 260)
    );
    return inferForegroundForWhite(
      classChunk,
      relPath,
      `${enclosingLine} ${snippet.includes("cursor-pointer bg-[#2A5BDB]") ? "bg-[#2A5BDB]" : ""}`
    );
  }
  if (token === "hover:text-white") {
    return inferForegroundForWhite(classChunk, relPath, enclosingLine);
  }

  if (EXACT_MAP.has(token)) {
    return EXACT_MAP.get(token);
  }

  return null;
}

/**
 * Rewrite all color utility tokens inside a single class string segment.
 */
function rewriteClassSegment(segment, relPath, fullSource, segOffset, unmapped) {
  let replacements = 0;
  const lineStart = fullSource.lastIndexOf("\n", segOffset) + 1;
  const lineEndIdx = fullSource.indexOf("\n", segOffset);
  const enclosingLine = fullSource.slice(
    lineStart,
    lineEndIdx === -1 ? fullSource.length : lineEndIdx
  );

  const updated = segment.replace(/\S+/g, (tok, localOffset) => {
    // Strip wrapping punctuation only if any slipped in
    if (!FORBIDDEN_TOKEN_RE.test(tok)) {
      return tok;
    }
    if (tok === "print:bg-white" || tok === "print:text-black") {
      return tok;
    }
    const replacement = rewriteToken(
      tok,
      segment,
      relPath,
      enclosingLine,
      fullSource,
      segOffset + localOffset
    );
    if (replacement === null) {
      const lineNumber = fullSource.slice(0, segOffset + localOffset).split(/\r?\n/).length;
      unmapped.push({ file: relPath, line: lineNumber, token: tok });
      return tok;
    }
    if (replacement !== tok) {
      replacements += 1;
    }
    return replacement;
  });

  return { updated, replacements };
}

/**
 * Pure source transform operating strictly on string/template literals inside JSX `className`
 * attributes (and `elements` object strings inside `layout.tsx`).
 */
export function transformSource(source, relPath = "unknown.tsx") {
  const normalizedRel = relPath.replace(/\\/g, "/");
  if (ALLOWLISTED_FILES.has(normalizedRel)) {
    return { code: source, replacements: 0, unmapped: [] };
  }

  const unmapped = [];
  let totalReplacements = 0;

  // Walk through `className=` attributes safely handling balanced `{ ... }` expressions.
  let out = "";
  let i = 0;
  const marker = "className=";

  while (i < source.length) {
    const idx = source.indexOf(marker, i);
    if (idx === -1) {
      out += source.slice(i);
      break;
    }

    // Ensure identifier boundary before `className=`
    const prevChar = idx > 0 ? source[idx - 1] : "";
    if (/[A-Za-z0-9_$]/.test(prevChar)) {
      out += source.slice(i, idx + marker.length);
      i = idx + marker.length;
      continue;
    }

    out += source.slice(i, idx + marker.length);
    let pos = idx + marker.length;

    if (source[pos] === '"' || source[pos] === "'") {
      const quote = source[pos];
      let end = pos + 1;
      while (end < source.length && source[end] !== quote) {
        if (source[end] === "\\") end += 1;
        end += 1;
      }
      const raw = source.slice(pos + 1, end);
      const { updated, replacements } = rewriteClassSegment(
        raw,
        normalizedRel,
        source,
        pos + 1,
        unmapped
      );
      totalReplacements += replacements;
      out += quote + updated + (end < source.length ? source[end] : "");
      i = Math.min(end + 1, source.length);
    } else if (source[pos] === "{") {
      // Find matching closing brace, rewriting every string literal & template quasi inside.
      let depth = 0;
      let cursor = pos;
      let exprOut = "";

      while (cursor < source.length) {
        const ch = source[cursor];
        if (ch === "{") {
          depth += 1;
          exprOut += ch;
          cursor += 1;
        } else if (ch === "}") {
          depth -= 1;
          exprOut += ch;
          cursor += 1;
          if (depth === 0) break;
        } else if (ch === '"' || ch === "'") {
          const q = ch;
          let end = cursor + 1;
          while (end < source.length && source[end] !== q) {
            if (source[end] === "\\") end += 1;
            end += 1;
          }
          const raw = source.slice(cursor + 1, end);
          const { updated, replacements } = rewriteClassSegment(
            raw,
            normalizedRel,
            source,
            cursor + 1,
            unmapped
          );
          totalReplacements += replacements;
          exprOut += q + updated + (end < source.length ? source[end] : "");
          cursor = Math.min(end + 1, source.length);
        } else if (ch === "`") {
          exprOut += "`";
          cursor += 1;
          let quasiStart = cursor;
          while (cursor < source.length && source[cursor] !== "`") {
            if (source[cursor] === "\\") {
              cursor += 2;
              continue;
            }
            if (source[cursor] === "$" && source[cursor + 1] === "{") {
              const quasi = source.slice(quasiStart, cursor);
              const { updated, replacements } = rewriteClassSegment(
                quasi,
                normalizedRel,
                source,
                quasiStart,
                unmapped
              );
              totalReplacements += replacements;
              exprOut += updated + "${";
              cursor += 2;
              // Parse nested interpolation expression until matching `}`
              let innerDepth = 1;
              while (cursor < source.length && innerDepth > 0) {
                const ic = source[cursor];
                if (ic === "{") {
                  innerDepth += 1;
                  exprOut += ic;
                  cursor += 1;
                } else if (ic === "}") {
                  innerDepth -= 1;
                  exprOut += ic;
                  cursor += 1;
                } else if (ic === '"' || ic === "'") {
                  const iq = ic;
                  let iend = cursor + 1;
                  while (iend < source.length && source[iend] !== iq) {
                    if (source[iend] === "\\") iend += 1;
                    iend += 1;
                  }
                  const iraw = source.slice(cursor + 1, iend);
                  const { updated: iup, replacements: irep } = rewriteClassSegment(
                    iraw,
                    normalizedRel,
                    source,
                    cursor + 1,
                    unmapped
                  );
                  totalReplacements += irep;
                  exprOut += iq + iup + (iend < source.length ? source[iend] : "");
                  cursor = Math.min(iend + 1, source.length);
                } else {
                  exprOut += ic;
                  cursor += 1;
                }
              }
              quasiStart = cursor;
            } else {
              cursor += 1;
            }
          }
          const finalQuasi = source.slice(quasiStart, cursor);
          const { updated, replacements } = rewriteClassSegment(
            finalQuasi,
            normalizedRel,
            source,
            quasiStart,
            unmapped
          );
          totalReplacements += replacements;
          exprOut += updated + (cursor < source.length ? source[cursor] : "");
          cursor += 1;
        } else {
          exprOut += ch;
          cursor += 1;
        }
      }

      out += exprOut;
      i = cursor;
    } else {
      i = pos;
    }
  }

  // Also rewrite Clerk `organizationSwitcherTrigger` string in header.tsx (inside `appearance.elements`)
  if (normalizedRel.endsWith("components/layout/header.tsx")) {
    out = out.replace(/(organizationSwitcherTrigger:\s*)"([^"]+)"/g, (_m, prefix, raw) => {
      const { updated, replacements } = rewriteClassSegment(raw, normalizedRel, out, 0, unmapped);
      totalReplacements += replacements;
      return `${prefix}"${updated}"`;
    });
  }

  return { code: out, replacements: totalReplacements, unmapped };
}

function walkFiles(dir) {
  const results = [];
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      if (entry.name === "test") continue;
      results.push(...walkFiles(full));
    } else if (/\.(ts|tsx)$/.test(entry.name)) {
      results.push(full);
    }
  }
  return results;
}

function runCli() {
  const args = process.argv.slice(2);
  const shouldWrite = args.includes("--write");
  const scriptDir = path.dirname(fileURLToPath(import.meta.url));
  const repoRoot = path.resolve(scriptDir, "../../../..");
  const srcDir = path.join(repoRoot, "apps/web/src");

  const files = walkFiles(srcDir);
  const summary = [];
  const allUnmapped = [];
  let totalReplacements = 0;

  for (const fullPath of files) {
    const relPath = path.relative(repoRoot, fullPath).replace(/\\/g, "/");
    if (ALLOWLISTED_FILES.has(relPath)) continue;

    const original = fs.readFileSync(fullPath, "utf8");
    const result = transformSource(original, relPath);
    if (result.unmapped.length > 0) {
      allUnmapped.push(...result.unmapped);
    }
    if (result.replacements > 0) {
      totalReplacements += result.replacements;
      summary.push({ file: relPath, replacements: result.replacements });
      if (shouldWrite && result.code !== original) {
        fs.writeFileSync(fullPath, result.code, "utf8");
      }
    }
  }

  console.log(
    `[tokenize-colors] mode=${shouldWrite ? "WRITE" : "DRY-RUN"} files_changed=${summary.length} total_replacements=${totalReplacements} unmapped=${allUnmapped.length}`
  );
  for (const row of summary) {
    console.log(`  ${row.replacements}\t${row.file}`);
  }
  if (allUnmapped.length > 0) {
    console.error("[tokenize-colors] Unmapped forbidden tokens:");
    for (const u of allUnmapped) {
      console.error(`  ${u.file}:${u.line}: ${u.token}`);
    }
    process.exit(1);
  }
}

const isMain =
  process.argv[1] && path.resolve(process.argv[1]) === path.resolve(fileURLToPath(import.meta.url));
if (isMain) {
  runCli();
}
