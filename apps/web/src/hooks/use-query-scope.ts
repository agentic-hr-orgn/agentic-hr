"use client";

import { useAuth } from "@clerk/nextjs";

export interface QueryScope {
  scope: string;
  userId: string | null;
  orgId: string | null;
  ready: boolean;
}

/**
 * Computes a deterministic per-user + per-org React Query cache scope key.
 * - Live sessions strictly require Clerk `isLoaded && isSignedIn && userId && orgId`.
 * - Dedicated E2E builds (`NEXT_PUBLIC_E2E_MOCK_AUTH === "true"`) fall back to
 *   `"e2e-user:e2e-org"` (constant-folded away in production `.next` builds;
 *   contains zero `scan-bundle.mjs` forbidden substrings).
 */
export function useQueryScope(): QueryScope {
  const { isLoaded, isSignedIn, userId, orgId } = useAuth();

  if (isLoaded && isSignedIn && userId && orgId) {
    return {
      scope: `${userId}:${orgId}`,
      userId,
      orgId,
      ready: true,
    };
  }

  if (process.env.NEXT_PUBLIC_E2E_MOCK_AUTH === "true") {
    return {
      scope: "e2e-user:e2e-org",
      userId: "e2e-user",
      orgId: "e2e-org",
      ready: true,
    };
  }

  return {
    scope: "unauthenticated",
    userId: null,
    orgId: null,
    ready: false,
  };
}
