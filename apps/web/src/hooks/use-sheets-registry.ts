"use client";

import { useAuth } from "@clerk/nextjs";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "@agentic-hr/contracts";
import { useAccess } from "@/hooks/use-access";
import { useHydrated } from "@/hooks/use-hydrated";
import { useQueryScope } from "@/hooks/use-query-scope";
import { ApiHttpError, ApiOfflineError, apiRequest, isAbortError } from "@/lib/api-request";
import { getAuthHeader } from "@/lib/auth-header";
import { API_BASE_URL } from "@/lib/platform";
import { queryKeys, USER_SCOPED_GC_TIME } from "@/lib/query-keys";

export type TenantSpreadsheetResponse = components["schemas"]["TenantSpreadsheetResponse"];
export type SheetsProvisionRequest = components["schemas"]["SheetsProvisionRequest"];
export type SheetsProvisionResponse = components["schemas"]["SheetsProvisionResponse"];

function buildHeaders(authHeader: string | null): Record<string, string> {
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  if (authHeader) {
    headers.Authorization = authHeader;
  }
  return headers;
}

/**
 * Lists active registered Google Spreadsheets (`GET /api/v1/connectors/sheets/spreadsheets`).
 * Strictly gated on `access.canManageConnectors` (Owner / Manager / HR Head) so plain employees
 * trigger zero background 403 requests on Settings mount.
 */
export function useTenantSpreadsheets(enabled = true) {
  const hydrated = useHydrated();
  const access = useAccess();
  const { getToken, isLoaded, isSignedIn } = useAuth();
  const { scope, ready } = useQueryScope();

  const query = useQuery<TenantSpreadsheetResponse[], Error>({
    queryKey: queryKeys.connectors.spreadsheets(scope),
    queryFn: async ({ signal }) => {
      const authHeader = await getAuthHeader(getToken, isLoaded, isSignedIn);
      const res = await apiRequest<TenantSpreadsheetResponse[]>(
        `${API_BASE_URL}/api/v1/connectors/sheets/spreadsheets`,
        { headers: buildHeaders(authHeader), signal },
        "Failed to load workspace spreadsheets"
      );

      if (res.kind === "live") return res.data;
      if (res.kind === "http_error") {
        throw new ApiHttpError(res.status, res.code, res.message, res.body);
      }
      if (isAbortError(res.error) || res.error instanceof ApiOfflineError) {
        throw res.error;
      }
      throw new ApiOfflineError("OFFLINE: Can't reach the server to load workspace spreadsheets.");
    },
    enabled: hydrated && ready && access.canManageConnectors && enabled,
    staleTime: 1000 * 30,
    gcTime: USER_SCOPED_GC_TIME,
    retry: false,
  });

  if (!hydrated) {
    return {
      ...query,
      data: undefined,
      error: null,
      isLoading: false,
      isFetching: false,
      isError: false,
      isSuccess: false,
    } as typeof query;
  }

  return query;
}

/**
 * Idempotently provisions tenant Google Spreadsheets (`POST /api/v1/connectors/sheets/provision`).
 * Zero optimistic UI: cache invalidation runs strictly after a live 200 response.
 */
export function useProvisionSpreadsheets() {
  const queryClient = useQueryClient();
  const { getToken, isLoaded, isSignedIn } = useAuth();

  return useMutation<SheetsProvisionResponse, Error, SheetsProvisionRequest | undefined>({
    mutationFn: async (payload) => {
      const authHeader = await getAuthHeader(getToken, isLoaded, isSignedIn);
      const res = await apiRequest<SheetsProvisionResponse>(
        `${API_BASE_URL}/api/v1/connectors/sheets/provision`,
        {
          method: "POST",
          headers: buildHeaders(authHeader),
          body: JSON.stringify(payload ?? {}),
        },
        "Failed to provision workspace spreadsheets"
      );

      if (res.kind === "live") return res.data;
      if (res.kind === "http_error") {
        throw new ApiHttpError(res.status, res.code, res.message, res.body);
      }
      if (isAbortError(res.error) || res.error instanceof ApiOfflineError) {
        throw res.error;
      }
      throw new ApiOfflineError(
        "OFFLINE: Can't reach the server; spreadsheets were not provisioned."
      );
    },
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.connectors.spreadsheetsAll() });
      void queryClient.invalidateQueries({ queryKey: queryKeys.connectors.all() });
    },
  });
}
