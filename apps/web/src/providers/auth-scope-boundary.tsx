"use client";

import React, { useEffect, useRef } from "react";
import { useAuth } from "@clerk/nextjs";
import { useQueryClient } from "@tanstack/react-query";
import { useRouter } from "next/navigation";
import { useConnectorStore } from "@/stores/connector-store";
import { useToastStore } from "@/stores/toast-store";
import { useUIStore } from "@/stores/ui-store";

interface ScopeSnapshot {
  initialized: boolean;
  userId: string | null;
  orgId: string | null;
  scope: string | null;
}

/**
 * Watches Clerk (userId, orgId) transitions inside QueryProvider and strictly isolates
 * per-user / per-org React Query caches and Zustand stores:
 * - Ignores initial boot (undefined -> loaded) and unchanged token refreshes.
 * - On any identity or org switch: cancels in-flight queries, clears cache, and resets stores.
 * - On true signed-in -> signed-out transition: additionally performs a hard redirect to /sign-in
 *   so zero JS heap memory survives on shared machines.
 * - On org switch for the same user: performs soft clear + router.refresh().
 */
export function AuthScopeBoundary({ children }: { children: React.ReactNode }) {
  const queryClient = useQueryClient();
  const router = useRouter();
  const { isLoaded, isSignedIn, userId, orgId } = useAuth();

  const prevRef = useRef<ScopeSnapshot>({
    initialized: false,
    userId: null,
    orgId: null,
    scope: null,
  });

  useEffect(() => {
    const isE2eMock = process.env.NEXT_PUBLIC_E2E_MOCK_AUTH === "true";

    if (!isLoaded && !isE2eMock) {
      return;
    }

    let nextUserId: string | null = null;
    let nextOrgId: string | null = null;
    let nextScope: string | null = null;

    if (isLoaded && isSignedIn && userId) {
      nextUserId = userId;
      nextOrgId = orgId ?? null;
      nextScope = orgId ? `${userId}:${orgId}` : `${userId}:no-org`;
    } else if (isE2eMock) {
      nextUserId = "e2e-user";
      nextOrgId = "e2e-org";
      nextScope = "e2e-user:e2e-org";
    } else {
      nextUserId = null;
      nextOrgId = null;
      nextScope = null;
    }

    const prev = prevRef.current;

    if (!prev.initialized) {
      prevRef.current = {
        initialized: true,
        userId: nextUserId,
        orgId: nextOrgId,
        scope: nextScope,
      };
      return;
    }

    if (prev.userId === nextUserId && prev.orgId === nextOrgId && prev.scope === nextScope) {
      return;
    }

    const wasSignedIn = prev.userId !== null;
    const isNowSignedOut = nextUserId === null;
    const isOrgSwitch = wasSignedIn && prev.userId === nextUserId && prev.orgId !== nextOrgId;

    prevRef.current = {
      initialized: true,
      userId: nextUserId,
      orgId: nextOrgId,
      scope: nextScope,
    };

    if (prev.scope !== nextScope) {
      void queryClient.cancelQueries();
      queryClient.clear();
      useUIStore.getState().setSidebarOpen(false);
      useToastStore.getState().clearToasts();
      useConnectorStore.getState().reset();
    }

    if (wasSignedIn && isNowSignedOut) {
      if (typeof window !== "undefined") {
        window.location.assign(new URL("/sign-in", window.location.origin).toString());
      }
      return;
    }

    if (isOrgSwitch) {
      router.refresh();
    }
  }, [isLoaded, isSignedIn, userId, orgId, queryClient, router]);

  return <>{children}</>;
}
