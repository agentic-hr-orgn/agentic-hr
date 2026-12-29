import { spawnSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const webDir = path.resolve(__dirname, "..");
const repoRoot = path.resolve(webDir, "../..");
const prepareScript = path.join(repoRoot, "apps", "api", "scripts", "e2e_prepare_db.py");

export default async function globalSetup() {
  const e2eApiPort = (process.env.E2E_API_PORT || "8000").trim();
  const e2eRunId = (process.env.E2E_RUN_ID || `setup-${process.pid}`).trim();
  const stateFile = path.resolve(
    process.env.E2E_STATE_FILE || path.join(webDir, "test-results", ".e2e-live-state.json")
  );
  const env = {
    ...process.env,
    ENVIRONMENT: "test",
    USE_FAKE_INTEGRATIONS: "true",
  };

  // Sweep stale leftover ephemeral E2E databases older than 2 hours without disturbing this run.
  const sweepResult = spawnSync(
    "uv",
    [
      "run",
      "--package",
      "agentic-hr-api",
      "python",
      prepareScript,
      "sweep-stale",
      "--older-than-hours",
      "2.0",
    ],
    { cwd: repoRoot, env, stdio: "inherit" }
  );
  if (sweepResult.status !== 0) {
    throw new Error(`[e2e-global-setup] sweep-stale failed with exit code ${sweepResult.status}.`);
  }

  // Ensure the state file exists (idempotent when e2e-api.mjs already created it).
  if (!fs.existsSync(stateFile)) {
    const createResult = spawnSync(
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
      { cwd: repoRoot, env, stdio: "inherit" }
    );
    if (createResult.status !== 0) {
      throw new Error(
        `[e2e-global-setup] e2e_prepare_db.py create failed with exit code ${createResult.status}.`
      );
    }
  }

  // Verify FastAPI readiness endpoint responds 200 OK with ready=true.
  const readyUrl = `http://127.0.0.1:${e2eApiPort}/health/ready`;
  const resp = await fetch(readyUrl, { cache: "no-store" });
  if (!resp.ok) {
    throw new Error(`[e2e-global-setup] ${readyUrl} returned HTTP ${resp.status}.`);
  }
  const body = await resp.json();
  if (!body || body.ready !== true) {
    throw new Error(`[e2e-global-setup] ${readyUrl} reported ready !== true.`);
  }
}
