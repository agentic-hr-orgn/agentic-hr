const IS_E2E_BUILD = process.env.NEXT_PUBLIC_E2E_MOCK_AUTH === "true";
const BUILD_TIME_API_URL = process.env.NEXT_PUBLIC_API_URL;

const TRUTHY_VALUES = new Set(["true", "1", "yes"]);
const LOCALHOST_HOSTS = new Set(["localhost", "127.0.0.1", "[::1]", "::1"]);

function isTruthyEnvFlag(value?: string): boolean {
  return typeof value === "string" && TRUTHY_VALUES.has(value.trim().toLowerCase());
}

function isLocalhostApiUrl(rawUrl?: string): boolean {
  if (!rawUrl || !rawUrl.trim()) {
    return true;
  }
  try {
    const parsed = new URL(rawUrl.trim());
    return LOCALHOST_HOSTS.has(parsed.hostname.toLowerCase());
  } catch {
    return false;
  }
}

export interface RuntimeAuthConfigInput {
  isE2eBuild: boolean;
  env?: Record<string, string | undefined>;
}

/**
 * Validates that runtime E2E auth flags match the compiled Next.js build mode
 * and never point an E2E build at a non-localhost API endpoint.
 */
export function assertSafeRuntimeAuthConfig({
  isE2eBuild,
  env = process.env,
}: RuntimeAuthConfigInput): void {
  if (!isE2eBuild) {
    if (isTruthyEnvFlag(env.PLAYWRIGHT) || isTruthyEnvFlag(env.ALLOW_E2E_AUTH_BYPASS)) {
      throw new Error(
        "Unsafe runtime auth config -- PLAYWRIGHT or ALLOW_E2E_AUTH_BYPASS cannot be enabled on a non-E2E build."
      );
    }
    return;
  }

  if (!isLocalhostApiUrl(env.NEXT_PUBLIC_API_URL)) {
    throw new Error(
      "Unsafe E2E auth config -- NEXT_PUBLIC_E2E_MOCK_AUTH=true is restricted to localhost API targets."
    );
  }
}

export async function register(): Promise<void> {
  const runtimeEnv: Record<string, string | undefined> = { ...process.env };
  if (!runtimeEnv.NEXT_PUBLIC_API_URL && BUILD_TIME_API_URL) {
    runtimeEnv.NEXT_PUBLIC_API_URL = BUILD_TIME_API_URL;
  }
  assertSafeRuntimeAuthConfig({ isE2eBuild: IS_E2E_BUILD, env: runtimeEnv });
}
