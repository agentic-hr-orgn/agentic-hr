import fs from "node:fs";
import path from "node:path";

const SCANNABLE_EXTENSIONS = new Set([".js", ".mjs", ".cjs", ".json", ".html", ".map", ".txt"]);

const FORBIDDEN_PERSONAL_DOMAIN = ["@", "gmail", ".com"].join("");
const FORBIDDEN_PERSONAL_DOMAIN_ORG_LABEL = `${FORBIDDEN_PERSONAL_DOMAIN}:org_`;
const FORBIDDEN_PERSONAL_DOMAIN_ORG_RE = new RegExp(
  `${FORBIDDEN_PERSONAL_DOMAIN.replace(".", "\\.")}:org_`
);

const FORBIDDEN_PATTERNS = [
  { label: "Bearer mock:", regex: /Bearer mock:/ },
  { label: "quote-mock:", regex: /["'`]mock:/ },
  { label: FORBIDDEN_PERSONAL_DOMAIN_ORG_LABEL, regex: FORBIDDEN_PERSONAL_DOMAIN_ORG_RE },
  { label: "DEV_MOCK_BEARER", regex: /DEV_MOCK_BEARER/ },
  { label: "navigator.webdriver", regex: /navigator\.webdriver/ },
  { label: "E2E_MOCK_BEARER", regex: /E2E_MOCK_BEARER/ },
  { label: "getE2eMockBearer", regex: /getE2eMockBearer/ },
];

const args = process.argv.slice(2).filter((arg) => arg !== "--");
if (args.length === 0 || !args[0]) {
  console.error("[scan-bundle] Usage: node scripts/scan-bundle.mjs <build-dir>");
  process.exit(1);
}

const targetDir = path.resolve(process.cwd(), args[0]);
const staticDir = path.join(targetDir, "static");
const serverDir = path.join(targetDir, "server");

if (!fs.existsSync(staticDir) || !fs.statSync(staticDir).isDirectory()) {
  console.error(`[scan-bundle] Build output invalid -- required directory not found: ${staticDir}`);
  process.exit(1);
}

/**
 * Recursively collects scannable artifact paths under a directory.
 * @param {string} dir
 * @param {string[]} out
 */
function collectFiles(dir, out) {
  if (!fs.existsSync(dir)) {
    return;
  }
  const entries = fs.readdirSync(dir, { withFileTypes: true });
  for (const entry of entries) {
    const fullPath = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      collectFiles(fullPath, out);
    } else if (entry.isFile() && SCANNABLE_EXTENSIONS.has(path.extname(entry.name).toLowerCase())) {
      out.push(fullPath);
    }
  }
}

/**
 * Computes 1-based line number and bounded snippet around a regex match index.
 * @param {string} content
 * @param {number} index
 * @returns {{ line: number, snippet: string }}
 */
function extractMatchLocation(content, index) {
  let line = 1;
  for (let i = 0; i < index; i += 1) {
    if (content.charCodeAt(i) === 10) {
      line += 1;
    }
  }
  const start = Math.max(0, index - 40);
  const end = Math.min(content.length, index + 60);
  const snippet = content.slice(start, end).replace(/[\r\n]+/g, " ");
  return { line, snippet };
}

/** @type {string[]} */
const filesToScan = [];
collectFiles(staticDir, filesToScan);
collectFiles(serverDir, filesToScan);

if (filesToScan.length === 0) {
  console.error(`[scan-bundle] No scannable bundle files found under ${targetDir}.`);
  process.exit(1);
}

/** @type {Array<{ relPath: string, line: number, label: string, snippet: string }>} */
const findings = [];

for (const filePath of filesToScan) {
  const content = fs.readFileSync(filePath, "utf8");
  for (const { label, regex } of FORBIDDEN_PATTERNS) {
    const match = regex.exec(content);
    if (match) {
      const { line, snippet } = extractMatchLocation(content, match.index);
      findings.push({
        relPath: path.relative(targetDir, filePath),
        line,
        label,
        snippet,
      });
    }
  }
}

if (findings.length > 0) {
  console.error(`[scan-bundle] Forbidden mock-auth or bypass pattern(s) detected in ${targetDir}:`);
  for (const hit of findings) {
    console.error(`  ${hit.relPath}:${hit.line} -- [${hit.label}] ${hit.snippet}`);
  }
  process.exit(1);
}

console.log(
  `[scan-bundle] Scanned ${filesToScan.length} files in ${args[0]} -- 0 forbidden patterns found.`
);
