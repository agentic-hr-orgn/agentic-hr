import { spawn } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const webDir = path.resolve(__dirname, "..");

const snapshotFiles = ["tsconfig.json", "next-env.d.ts"].map((relPath) => {
  const fullPath = path.join(webDir, relPath);
  const exists = fs.existsSync(fullPath);
  return {
    fullPath,
    exists,
    content: exists ? fs.readFileSync(fullPath, "utf8") : null,
  };
});

const nextBin = path.join(webDir, "node_modules", "next", "dist", "bin", "next");

const e2eApiPort = (process.env.E2E_API_PORT || "8000").trim();
const e2eApiUrl = (process.env.NEXT_PUBLIC_API_URL || `http://127.0.0.1:${e2eApiPort}`).trim();

const buildEnv = {
  ...process.env,
  NEXT_PUBLIC_E2E_MOCK_AUTH: "true",
  NEXT_PUBLIC_API_URL: e2eApiUrl,
  NEXT_DIST_DIR: ".next-e2e",
  NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY:
    process.env.NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY ||
    "pk_test_c2luY2VyZS1lc2NhcmdvdC05NTkuY2xlcmsuYWNjb3VudHMuZGV2JA",
};

/**
 * Executes the isolated E2E Next.js build into .next-e2e and restores
 * tsconfig.json / next-env.d.ts so Next.js distDir typegen never dirties git.
 * @returns {Promise<number>}
 */
function runBuild() {
  return new Promise((resolve, reject) => {
    const child = spawn(process.execPath, [nextBin, "build", "--webpack"], {
      cwd: webDir,
      env: buildEnv,
      stdio: "inherit",
    });
    child.on("error", reject);
    child.on("close", (code) => resolve(code ?? 1));
  });
}

let exitCode = 1;
try {
  exitCode = await runBuild();
} finally {
  for (const snap of snapshotFiles) {
    if (snap.exists && snap.content !== null) {
      const current = fs.existsSync(snap.fullPath) ? fs.readFileSync(snap.fullPath, "utf8") : null;
      if (current !== snap.content) {
        fs.writeFileSync(snap.fullPath, snap.content, "utf8");
      }
    }
  }
  for (const cleanupSubdir of ["types", "dev"]) {
    const target = path.join(webDir, ".next-e2e", cleanupSubdir);
    if (fs.existsSync(target)) {
      fs.rmSync(target, { recursive: true, force: true });
    }
  }
}

process.exit(exitCode);
