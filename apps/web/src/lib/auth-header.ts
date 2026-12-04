/**
 * Returns true ONLY in dedicated E2E / unit-test builds where NEXT_PUBLIC_E2E_MOCK_AUTH === "true".
 * Next.js constant-folds this to false in production (.next) builds.
 */
export function isAutomatedTestSession(): boolean {
  return process.env.NEXT_PUBLIC_E2E_MOCK_AUTH === "true";
}

/**
 * Gates authenticated React Query hooks so live browser sessions wait until Clerk
 * finishes loading and has a signed-in user before firing API calls.
 */
export function isAuthQueryReady(isLoaded?: boolean, isSignedIn?: boolean): boolean {
  return Boolean((isLoaded && isSignedIn) || isAutomatedTestSession());
}

/**
 * Resolves the Authorization header for FastAPI calls.
 * - Real browser sessions strictly use the signed-in Clerk JWT and NEVER fall back to
 *   a hardcoded dev owner token while Clerk is loading or signed out.
 * - Isolated E2E / test builds dynamically import the synthetic test bearer helper.
 */
export async function getAuthHeader(
  getToken?: () => Promise<string | null>,
  isLoaded?: boolean,
  isSignedIn?: boolean
): Promise<string | null> {
  if (getToken && isLoaded && isSignedIn) {
    try {
      const token = await getToken();
      if (token) {
        return token.startsWith("Bearer ") ? token : `Bearer ${token}`;
      }
    } catch {
      return null;
    }
    return null;
  }

  if (process.env.NEXT_PUBLIC_E2E_MOCK_AUTH === "true") {
    const { getE2eMockBearer } = await import("./test-support/e2e-mock-auth");
    return getE2eMockBearer();
  }

  return null;
}

export async function formatBearerToken(authToken?: string | null): Promise<string | null> {
  if (authToken) {
    return authToken.startsWith("Bearer ") ? authToken : `Bearer ${authToken}`;
  }
  if (process.env.NEXT_PUBLIC_E2E_MOCK_AUTH === "true") {
    const { getE2eMockBearer } = await import("./test-support/e2e-mock-auth");
    return getE2eMockBearer();
  }
  return null;
}
