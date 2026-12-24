"use client";

import { useQuery } from "@tanstack/react-query";
import { apiClient, type HealthResponse } from "@agentic-hr/contracts";
import { createTimedSignal, HEALTH_CHECK_TIMEOUT_MS } from "@/lib/api-request";
import { queryKeys } from "@/lib/query-keys";

/**
 * TanStack Query hook that fetches health check telemetry from the FastAPI backend
 * using the generated OpenAPI TypeScript client with a 10 s timeout + AbortSignal propagation.
 */
export function useHealthQuery() {
  return useQuery<HealthResponse>({
    queryKey: queryKeys.health.status(),
    queryFn: async ({ signal }) => {
      const timed = createTimedSignal(signal, HEALTH_CHECK_TIMEOUT_MS);
      try {
        const { data, error } = await apiClient.GET("/health", { signal: timed.signal });
        if (error || !data) {
          throw new Error(
            typeof error === "string" ? error : "Failed to reach backend health endpoint"
          );
        }
        return data;
      } finally {
        timed.cleanup();
      }
    },
    refetchInterval: 30000,
  });
}
