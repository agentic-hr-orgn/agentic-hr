import fs from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";

const REPO_ROOT = path.resolve(import.meta.dirname, "../../../..");

// Dynamically construct forbidden literals so this test never triggers itself or repo greps.
const FORBIDDEN_GMAIL = ["@", "gmail", ".com"].join("");
const FORBIDDEN_TEST_PREFIX = ["agentic.hr.", "test.ubaid"].join("");
const FORBIDDEN_PERSONAL_LOCAL = ["ubaid", "@"].join("");

const FORBIDDEN_RE = new RegExp(
  [FORBIDDEN_GMAIL, FORBIDDEN_TEST_PREFIX, FORBIDDEN_PERSONAL_LOCAL]
    .map((literal) => literal.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"))
    .join("|"),
  "i"
);

const SKIP_DIRS = new Set([
  "node_modules",
  ".next",
  ".next-e2e",
  "test-results",
  "playwright-report",
]);
const TEXT_EXTENSIONS = new Set([
  ".ts",
  ".tsx",
  ".js",
  ".mjs",
  ".cjs",
  ".json",
  ".css",
  ".md",
  ".html",
]);

function scanText(relPath: string, content: string): string[] {
  const hits: string[] = [];
  const lines = content.split(/\r?\n/);
  for (let i = 0; i < lines.length; i += 1) {
    const match = FORBIDDEN_RE.exec(lines[i] ?? "");
    if (match) {
      hits.push(`${relPath}:${i + 1}: matched '${match[0]}'`);
    }
  }
  return hits;
}

function collectFiles(dir: string, out: string[]): void {
  if (!fs.existsSync(dir)) return;
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      if (SKIP_DIRS.has(entry.name)) continue;
      collectFiles(full, out);
    } else if (entry.isFile() && TEXT_EXTENSIONS.has(path.extname(entry.name).toLowerCase())) {
      out.push(full);
    }
  }
}

describe("P3-07: zero personal identifiers in apps/web and packages/contracts/src", () => {
  it("finds zero personal email or test-account identifier leaks across web and contracts", () => {
    const targets: string[] = [];
    collectFiles(path.join(REPO_ROOT, "apps/web/src"), targets);
    collectFiles(path.join(REPO_ROOT, "apps/web/e2e"), targets);
    collectFiles(path.join(REPO_ROOT, "apps/web/scripts"), targets);
    collectFiles(path.join(REPO_ROOT, "packages/contracts/src"), targets);

    expect(targets.length).toBeGreaterThan(40);

    const violations: string[] = [];
    for (const filePath of targets) {
      const rel = path.relative(REPO_ROOT, filePath).replaceAll("\\", "/");
      const content = fs.readFileSync(filePath, "utf8");
      violations.push(...scanText(rel, content));
    }

    expect(violations).toEqual([]);
  });

  it("negative self-test catches dynamically planted personal identifiers", () => {
    const plantedGmail = `contact=alice${"@"}GMAIL.COM`;
    expect(scanText("synthetic/sample.ts", plantedGmail)).toHaveLength(1);

    const plantedPrefix = `id='${["agentic.hr.", "test.ubaid.owner"].join("")}'`;
    expect(scanText("synthetic/sample.tsx", plantedPrefix)).toHaveLength(1);

    const plantedLocal = `email='${["ubaid", "@", "acme.internal"].join("")}'`;
    expect(scanText("synthetic/fixture.ts", plantedLocal)).toHaveLength(1);
  });
});
