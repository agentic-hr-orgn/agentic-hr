import fs from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";

const REPO_ROOT = path.resolve(import.meta.dirname, "../../../..");

// Dynamically construct forbidden literals so this test never triggers itself or repo greps.
const FORBIDDEN_PERSONAL_NAME = ["ub", "aid"].join("");
const FORBIDDEN_GMAIL = ["@", "gmail", ".com"].join("");
const FORBIDDEN_TEST_PREFIX = ["agentic.hr.test.", FORBIDDEN_PERSONAL_NAME].join("");
const FORBIDDEN_PERSONAL_LOCAL = [FORBIDDEN_PERSONAL_NAME, "@"].join("");

const FORBIDDEN_RE = new RegExp(
  [FORBIDDEN_GMAIL, FORBIDDEN_TEST_PREFIX, FORBIDDEN_PERSONAL_LOCAL, FORBIDDEN_PERSONAL_NAME]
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
  "__pycache__",
  ".pytest_cache",
  ".ruff_cache",
  ".venv",
  ".local_storage",
  ".git",
]);
const SKIP_FILES = new Set(["pnpm-lock.yaml", "uv.lock"]);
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
  ".py",
  ".toml",
  ".yml",
  ".yaml",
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
    } else if (
      entry.isFile() &&
      !SKIP_FILES.has(entry.name) &&
      TEXT_EXTENSIONS.has(path.extname(entry.name).toLowerCase())
    ) {
      out.push(full);
    }
  }
}

describe("P3-07 / P3-50: zero personal identifiers across apps, packages, scripts, and docs", () => {
  it("finds zero personal email, name, or test-account identifier leaks across the repository", () => {
    const targets: string[] = [];
    collectFiles(path.join(REPO_ROOT, "apps"), targets);
    collectFiles(path.join(REPO_ROOT, "packages"), targets);
    collectFiles(path.join(REPO_ROOT, "scripts"), targets);
    collectFiles(path.join(REPO_ROOT, "docs"), targets);

    expect(targets.length).toBeGreaterThan(100);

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

    const plantedPrefix = `id='${["agentic.hr.test.", FORBIDDEN_PERSONAL_NAME, ".owner"].join("")}'`;
    expect(scanText("synthetic/sample.tsx", plantedPrefix)).toHaveLength(1);

    const plantedLocal = `email='${[FORBIDDEN_PERSONAL_NAME, "@", "acme.internal"].join("")}'`;
    expect(scanText("synthetic/fixture.ts", plantedLocal)).toHaveLength(1);

    const plantedName = `name='${FORBIDDEN_PERSONAL_NAME.toUpperCase()} Owner'`;
    expect(scanText("synthetic/fixture.json", plantedName)).toHaveLength(1);
  });
});
