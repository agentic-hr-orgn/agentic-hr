import { spawn, spawnSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const webDir = path.resolve(__dirname, "..");
const repoRoot = path.resolve(webDir, "../..");
const apiDir = path.join(repoRoot, "apps", "api");
const prepareScript = path.join(apiDir, "scripts", "e2e_prepare_db.py");

const e2eApiPort = (process.env.E2E_API_PORT || "8000").trim();
const e2eWebPort = (process.env.E2E_WEB_PORT || "3000").trim();
const e2eRunId = (process.env.E2E_RUN_ID || `local-${process.pid}-${Date.now()}`).trim();
const stateFile = path.resolve(
  process.env.E2E_STATE_FILE || path.join(webDir, "test-results", ".e2e-live-state.json")
);

const DEFAULT_TEST_FIELD_KEY = "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=";

/**
 * Parses KEY=VALUE entries from the repository root .env without printing values.
 * @param {string} envPath
 * @returns {Record<string, string>}
 */
function readEnvFile(envPath) {
  /** @type {Record<string, string>} */
  const values = {};
  if (!fs.existsSync(envPath)) {
    return values;
  }
  const content = fs.readFileSync(envPath, "utf8");
  for (const rawLine of content.split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line || line.startsWith("#")) {
      continue;
    }
    const eqIdx = line.indexOf("=");
    if (eqIdx <= 0) {
      continue;
    }
    const key = line.slice(0, eqIdx).trim();
    let val = line.slice(eqIdx + 1).trim();
    if ((val.startsWith('"') && val.endsWith('"')) || (val.startsWith("'") && val.endsWith("'"))) {
      val = val.slice(1, -1);
    }
    values[key] = val;
  }
  return values;
}

/**
 * Replaces the database path component of a SQLAlchemy database URL safely in memory.
 * @param {string} rawUrl
 * @param {string} dbName
 * @returns {string}
 */
function replaceDatabaseName(rawUrl, dbName) {
  const parsed = new URL(rawUrl);
  parsed.pathname = `/${dbName}`;
  return parsed.toString();
}

/**
 * Kills a child process and its full descendant tree cleanly (Windows-safe).
 * On Linux/macOS, `detached: false` keeps uv + uvicorn inside Playwright's process group,
 * so signaling the child directly avoids leaving orphaned process groups holding stdio pipes open.
 * @param {import("node:child_process").ChildProcess | null} child
 * @param {NodeJS.Signals} [signal]
 */
function killProcessTree(child, signal = "SIGTERM") {
  if (!child || !child.pid) {
    return;
  }
  if (process.platform === "win32") {
    spawnSync("taskkill", ["/pid", String(child.pid), "/T", "/F"], { stdio: "ignore" });
    return;
  }
  try {
    child.kill(signal);
  } catch {
    // Process already exited.
  }
}

/**
 * Invokes e2e_prepare_db.py drop when startup fails before globalTeardown runs.
 */
function emergencyDropDb() {
  if (!fs.existsSync(stateFile)) {
    return;
  }
  spawnSync(
    "uv",
    [
      "run",
      "--package",
      "agentic-hr-api",
      "python",
      prepareScript,
      "drop",
      "--state-file",
      stateFile,
    ],
    {
      cwd: repoRoot,
      env: { ...process.env, ENVIRONMENT: "test", USE_FAKE_INTEGRATIONS: "true" },
      stdio: "inherit",
    }
  );
}

const fileEnv = readEnvFile(path.join(repoRoot, ".env"));
const getConfig = (key) => {
  const fromProc = process.env[key];
  if (typeof fromProc === "string" && fromProc.trim()) {
    return fromProc.trim();
  }
  const fromFile = fileEnv[key];
  if (typeof fromFile === "string" && fromFile.trim()) {
    return fromFile.trim();
  }
  return "";
};

const prepareResult = spawnSync(
  "uv",
  [
    "run",
    "--package",
    "agentic-hr-api",
    "python",
    prepareScript,
    "create",
    "--state-file",
    stateFile,
    "--run-id",
    e2eRunId,
  ],
  {
    cwd: repoRoot,
    env: {
      ...process.env,
      ENVIRONMENT: "test",
      USE_FAKE_INTEGRATIONS: "true",
    },
    stdio: ["ignore", "pipe", "inherit"],
    encoding: "utf8",
  }
);

if (prepareResult.status !== 0) {
  console.error(
    `[e2e-api] Failed to prepare ephemeral E2E database (exit ${prepareResult.status}).`
  );
  process.exit(prepareResult.status ?? 1);
}

/** @type {{ run_id: string; db_name: string; storage_root: string; seeded_policy_id?: string; seeded_policy_title?: string }} */
const state = JSON.parse(fs.readFileSync(stateFile, "utf8"));
const baseAppUrl = getConfig("DATABASE_URL");
const baseMigUrl = getConfig("MIGRATION_DATABASE_URL") || getConfig("PROVISION_ADMIN_URL");
if (!baseAppUrl || !baseMigUrl) {
  console.error(
    "[e2e-api] DATABASE_URL and MIGRATION_DATABASE_URL must be configured in env or .env."
  );
  emergencyDropDb();
  process.exit(1);
}

const ephAppUrl = replaceDatabaseName(baseAppUrl, state.db_name);
const ephMigUrl = replaceDatabaseName(baseMigUrl, state.db_name);

/** @type {import("node:child_process").ChildProcess | null} */
let apiChild = null;
let shuttingDown = false;

function shutdown(exitCode = 0) {
  if (shuttingDown) {
    return;
  }
  shuttingDown = true;
  killProcessTree(apiChild, "SIGTERM");
  apiChild = null;
  process.exit(exitCode);
}

process.on("SIGINT", () => shutdown(0));
process.on("SIGTERM", () => shutdown(0));
process.on("exit", () => {
  killProcessTree(apiChild, "SIGKILL");
});

console.log(
  `[e2e-api] Starting FastAPI E2E server on http://127.0.0.1:${e2eApiPort} (db=${state.db_name}, web_port=${e2eWebPort}).`
);

apiChild = spawn(
  "uv",
  [
    "run",
    "--package",
    "agentic-hr-api",
    "python",
    "-m",
    "uvicorn",
    "--factory",
    "scripts.e2e_prepare_db:create_e2e_asgi_app",
    "--host",
    "127.0.0.1",
    "--port",
    e2eApiPort,
  ],
  {
    cwd: apiDir,
    detached: false,
    env: {
      ...process.env,
      ENVIRONMENT: "test",
      USE_FAKE_INTEGRATIONS: "true",
      INGEST_INLINE: "true",
      RATE_LIMIT_ENABLED: "false",
      STORAGE_BACKEND: "local",
      AGENTIC_HR_LOCAL_STORAGE_ROOT: state.storage_root,
      DATABASE_URL: ephAppUrl,
      MIGRATION_DATABASE_URL: ephMigUrl,
      REDIS_URL: getConfig("REDIS_URL") || "redis://127.0.0.1:6379/0",
      CLERK_ISSUER: getConfig("CLERK_ISSUER") || "https://clerk.ci.agentic-hr.local",
      CLERK_JWKS_URL:
        getConfig("CLERK_JWKS_URL") || "https://clerk.ci.agentic-hr.local/.well-known/jwks.json",
      FIELD_ENCRYPTION_KEY: getConfig("FIELD_ENCRYPTION_KEY") || DEFAULT_TEST_FIELD_KEY,
      FIELD_ENCRYPTION_KEY_ID: getConfig("FIELD_ENCRYPTION_KEY_ID") || "e2e-test-kek-v1",
      E2E_WEB_PORT: e2eWebPort,
      E2E_API_PORT: e2eApiPort,
    },
    stdio: ["ignore", "inherit", "inherit"],
  }
);

apiChild.on("error", (err) => {
  console.error(`[e2e-api] Failed to spawn uvicorn: ${err.message}`);
  emergencyDropDb();
  shutdown(1);
});

apiChild.on("close", (code) => {
  if (!shuttingDown) {
    console.error(`[e2e-api] uvicorn exited unexpectedly with code ${code ?? 1}.`);
    emergencyDropDb();
    shutdown(code ?? 1);
  }
});
