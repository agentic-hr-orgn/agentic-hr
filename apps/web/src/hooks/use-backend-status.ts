"use client";

import { useHealthQuery } from "@/hooks/use-health";
import { useHydrated } from "@/hooks/use-hydrated";

export type BackendStatusKind = "live" | "offline" | "checking";

export function useBackendStatus() {
  const hydrated = useHydrated();
  const query = useHealthQuery();

  if (!hydrated) {
    return {
      status: "checking" as BackendStatusKind,
      health: null,
      isLive: false,
      isOffline: false,
      isChecking: true,
      useFakeIntegrations: false,
      refetch: query.refetch,
      isFetching: false,
    };
  }

  const rawStatus: string | undefined = query.data?.status;
  const isHealthy = rawStatus === "healthy" || rawStatus === "ok";

  let status: BackendStatusKind = "checking";
  if (query.data && isHealthy) {
    status = "live";
  } else if (query.isError || (query.data && !isHealthy)) {
    status = "offline";
  }

  return {
    status,
    health: query.data ?? null,
    isLive: status === "live",
    isOffline: status === "offline",
    isChecking: status === "checking",
    useFakeIntegrations: query.data?.use_fake_integrations === true,
    refetch: query.refetch,
    isFetching: query.isFetching,
  };
}
