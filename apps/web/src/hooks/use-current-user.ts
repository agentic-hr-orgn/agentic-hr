"use client";

import { useAuth } from "@clerk/nextjs";
import { useQuery } from "@tanstack/react-query";
import { useHydrated } from "@/hooks/use-hydrated";
import { useQueryScope } from "@/hooks/use-query-scope";
import { ApiHttpError, ApiOfflineError, apiRequest } from "@/lib/api-request";
import { getAuthHeader } from "@/lib/auth-header";
import { API_BASE_URL } from "@/lib/platform";
import { queryKeys, USER_SCOPED_GC_TIME } from "@/lib/query-keys";

export interface AuthenticatedUserContext {
  user_id: string;
  clerk_user_id: string;
  email: string;
  name: string | null;
  tenant_id: string;
  clerk_org_id: string;
  tenant_name: string;
  role: "owner" | "manager" | "employee" | string;
  is_hr_head: boolean;
  is_payroll_admin: boolean;
  permissions: string[];
  tenant_timezone?: string;
  ui_locale?: "en" | "ur";
}

export function useCurrentUser() {
  const hydrated = useHydrated();
  const { getToken, isLoaded, isSignedIn } = useAuth();
  const { scope, ready } = useQueryScope();

  const query = useQuery<AuthenticatedUserContext | null, Error>({
    queryKey: queryKeys.auth.me(scope),
    queryFn: async ({ signal }) => {
      const authHeader = await getAuthHeader(getToken, isLoaded, isSignedIn);
      const headers: Record<string, string> = { "Content-Type": "application/json" };
      if (authHeader) {
        headers.Authorization = authHeader;
      }

      const res = await apiRequest<AuthenticatedUserContext>(
        `${API_BASE_URL}/api/v1/auth/me`,
        { headers, signal },
        "Auth context request failed"
      );

      if (res.kind === "live") return res.data;
      if (res.kind === "http_error") {
        throw new ApiHttpError(res.status, res.code, res.message, res.body);
      }
      if (res.error instanceof ApiOfflineError) throw res.error;
      throw new ApiOfflineError("OFFLINE: FastAPI backend is unreachable.");
    },
    enabled: hydrated && ready,
    staleTime: 1000 * 60 * 5,
    gcTime: USER_SCOPED_GC_TIME,
    retry: 1,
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
