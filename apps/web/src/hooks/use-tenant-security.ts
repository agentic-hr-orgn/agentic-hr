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

export type TenantSecuritySettingsResponse =
  components["schemas"]["TenantSecuritySettingsResponse"];
export type TenantSecuritySettingsUpdateRequest =
  components["schemas"]["TenantSecuritySettingsUpdateRequest"];

function buildHeaders(authHeader: string | null): Record<string, string> {
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  if (authHeader) {
    headers.Authorization = authHeader;
  }
  return headers;
}

/**
 * Fetches per-tenant governance security settings (`GET /api/v1/settings/security`).
 * Strictly gated on `access.isHrAdmin` (Owner / HR Head) so lower-privilege roles trigger
 * zero background 403 requests on Settings mount.
 */
export function useTenantSecuritySettings(enabled = true) {
  const hydrated = useHydrated();
  const access = useAccess();
  const { getToken, isLoaded, isSignedIn } = useAuth();
  const { scope, ready } = useQueryScope();

  const query = useQuery<TenantSecuritySettingsResponse, Error>({
    queryKey: queryKeys.settings.security(scope),
    queryFn: async ({ signal }) => {
      const authHeader = await getAuthHeader(getToken, isLoaded, isSignedIn);
      const res = await apiRequest<TenantSecuritySettingsResponse>(
        `${API_BASE_URL}/api/v1/settings/security`,
        { headers: buildHeaders(authHeader), signal },
        "Failed to load tenant security settings"
      );

      if (res.kind === "live") return res.data;
      if (res.kind === "http_error") {
        throw new ApiHttpError(res.status, res.code, res.message, res.body);
      }
      if (isAbortError(res.error) || res.error instanceof ApiOfflineError) {
        throw res.error;
      }
      throw new ApiOfflineError(
        "OFFLINE: Can't reach the server to load tenant security settings."
      );
    },
    enabled: hydrated && ready && access.isHrAdmin && enabled,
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
 * Updates per-tenant security settings (`PUT /api/v1/settings/security`).
 * Zero optimistic UI: cache updates happen strictly after a verified live 200 response.
 */
export function useUpdateTenantSecuritySettings() {
  const queryClient = useQueryClient();
  const { getToken, isLoaded, isSignedIn } = useAuth();
  const { scope } = useQueryScope();

  return useMutation<TenantSecuritySettingsResponse, Error, TenantSecuritySettingsUpdateRequest>({
    mutationFn: async (payload) => {
      const authHeader = await getAuthHeader(getToken, isLoaded, isSignedIn);
      const res = await apiRequest<TenantSecuritySettingsResponse>(
        `${API_BASE_URL}/api/v1/settings/security`,
        {
          method: "PUT",
          headers: buildHeaders(authHeader),
          body: JSON.stringify(payload),
        },
        "Failed to update tenant security settings"
      );

      if (res.kind === "live") {
        return res.data;
      }
      if (res.kind === "http_error") {
        throw new ApiHttpError(res.status, res.code, res.message, res.body);
      }
      if (isAbortError(res.error) || res.error instanceof ApiOfflineError) {
        throw res.error;
      }
      throw new ApiOfflineError(
        "OFFLINE: Can't reach the server; security settings were not changed."
      );
    },
    onSuccess: (updated) => {
      queryClient.setQueryData<TenantSecuritySettingsResponse>(
        queryKeys.settings.security(scope),
        updated
      );
      void queryClient.invalidateQueries({ queryKey: queryKeys.settings.securityAll() });
    },
  });
}
