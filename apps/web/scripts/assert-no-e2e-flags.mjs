const FORBIDDEN_FLAGS = ["NEXT_PUBLIC_E2E_MOCK_AUTH", "PLAYWRIGHT", "ALLOW_E2E_AUTH_BYPASS"];
const TRUTHY_VALUES = new Set(["true", "1", "yes"]);

/**
 * Checks whether an env value is truthy for E2E bypass flags.
 * @param {string | undefined} value
 * @returns {boolean}
 */
function isTruthyFlag(value) {
  return typeof value === "string" && TRUTHY_VALUES.has(value.trim().toLowerCase());
}

const activeFlags = FORBIDDEN_FLAGS.filter((name) => isTruthyFlag(process.env[name]));

if (activeFlags.length > 0) {
  console.error(
    `[assert-no-e2e-flags] Refusing production build -- forbidden E2E flags are set: ${activeFlags.join(", ")}. Use "pnpm --filter @agentic-hr/web build:e2e" for isolated E2E builds.`
  );
  process.exit(1);
}
