import { spawnSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const webDir = path.resolve(__dirname, "..");
const repoRoot = path.resolve(webDir, "../..");
const prepareScript = path.join(repoRoot, "apps", "api", "scripts", "e2e_prepare_db.py");

export default async function globalTeardown() {
  const stateFile = path.resolve(
    process.env.E2E_STATE_FILE || path.join(webDir, "test-results", ".e2e-live-state.json")
  );
  if (!fs.existsSync(stateFile)) {
    return;
  }

  const dropResult = spawnSync(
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
      env: {
        ...process.env,
        ENVIRONMENT: "test",
        USE_FAKE_INTEGRATIONS: "true",
      },
      stdio: "inherit",
    }
  );
  if (dropResult.status !== 0) {
    throw new Error(
      `[e2e-global-teardown] e2e_prepare_db.py drop failed with exit code ${dropResult.status}.`
    );
  }
}
