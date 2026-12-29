import path from "node:path";
import { defineConfig, devices } from "@playwright/test";

const e2eWebPort = (process.env.E2E_WEB_PORT || "3000").trim();
const e2eApiPort = (process.env.E2E_API_PORT || "8000").trim();
const baseURL = process.env.PLAYWRIGHT_TEST_BASE_URL || `http://127.0.0.1:${e2eWebPort}`;
const apiURL = `http://127.0.0.1:${e2eApiPort}`;

const stateFile = path.resolve(
  process.env.E2E_STATE_FILE || path.join(__dirname, "test-results", ".e2e-live-state.json")
);
const runId = process.env.E2E_RUN_ID || `e2e-${process.pid}-${Date.now()}`;
process.env.E2E_STATE_FILE = stateFile;
process.env.E2E_RUN_ID = runId;

function isMockedOnlyInvocation(argv: string[], suiteEnv?: string): boolean {
  if ((suiteEnv || "").trim().toLowerCase() === "mocked") {
    return true;
  }
  const hasMockedProject = argv.some(
    (arg, idx) => arg === "--project=mocked" || (arg === "--project" && argv[idx + 1] === "mocked")
  );
  const hasLiveProject = argv.some(
    (arg, idx) => arg === "--project=live" || (arg === "--project" && argv[idx + 1] === "live")
  );
  if (hasMockedProject && !hasLiveProject) {
    return true;
  }
  const targetsMockedDir = argv.some(
    (arg) => arg.includes("e2e/mocked") || arg.includes("e2e\\mocked")
  );
  const targetsLiveDir = argv.some((arg) => arg.includes("e2e/live") || arg.includes("e2e\\live"));
  return targetsMockedDir && !targetsLiveDir;
}

const mockedOnly = isMockedOnlyInvocation(process.argv, process.env.E2E_SUITE);

const clerkPublishableKey =
  process.env.NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY ||
  "pk_test_c2luY2VyZS1lc2NhcmdvdC05NTkuY2xlcmsuYWNjb3VudHMuZGV2JA";

const nextWebServer = {
  command: `node node_modules/next/dist/bin/next start -H 127.0.0.1 -p ${e2eWebPort}`,
  cwd: __dirname,
  url: `${baseURL}/sign-in`,
  env: {
    NEXT_DIST_DIR: ".next-e2e",
    NEXT_PUBLIC_API_URL: apiURL,
    PLAYWRIGHT: "true",
    ALLOW_E2E_AUTH_BYPASS: "true",
    NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY: clerkPublishableKey,
    PORT: e2eWebPort,
  },
  reuseExistingServer: !process.env.CI,
  timeout: 60 * 1000,
  gracefulShutdown: { signal: "SIGTERM" as const, timeout: 5000 },
};

const apiWebServer = {
  command: "node scripts/e2e-api.mjs",
  cwd: __dirname,
  url: `${apiURL}/health/ready`,
  env: {
    E2E_API_PORT: e2eApiPort,
    E2E_WEB_PORT: e2eWebPort,
    E2E_STATE_FILE: stateFile,
    E2E_RUN_ID: runId,
  },
  reuseExistingServer: !process.env.CI,
  timeout: 120 * 1000,
  gracefulShutdown: { signal: "SIGTERM" as const, timeout: 5000 },
};

export default defineConfig({
  testDir: "./e2e",
  fullyParallel: true,
  forbidOnly: !!process.env.CI,
  retries: process.env.CI ? 2 : 0,
  workers: 1,
  reporter: "list",
  ...(mockedOnly
    ? {}
    : {
        globalSetup: "./scripts/e2e-global-setup.mjs",
        globalTeardown: "./scripts/e2e-global-teardown.mjs",
      }),
  use: {
    baseURL,
    trace: "on-first-retry",
    screenshot: "only-on-failure",
  },
  projects: [
    {
      name: "mocked",
      testDir: "./e2e/mocked",
      fullyParallel: true,
      use: { ...devices["Desktop Chrome"] },
    },
    {
      name: "live",
      testDir: "./e2e/live",
      fullyParallel: false,
      use: { ...devices["Desktop Chrome"] },
    },
  ],
  webServer: mockedOnly ? [nextWebServer] : [apiWebServer, nextWebServer],
});
