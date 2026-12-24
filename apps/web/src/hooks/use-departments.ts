"use client";

import { useAuth } from "@clerk/nextjs";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { Department, DepartmentCreateRequest } from "@agentic-hr/contracts";
import { useQueryScope } from "@/hooks/use-query-scope";
import { ApiHttpError, ApiOfflineError, apiRequest } from "@/lib/api-request";
import { getAuthHeader } from "@/lib/auth-header";
import { API_BASE_URL } from "@/lib/platform";
import { queryKeys, USER_SCOPED_GC_TIME } from "@/lib/query-keys";

function buildJsonHeaders(authHeader: string | null): Record<string, string> {
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  if (authHeader) {
    headers.Authorization = authHeader;
  }
  return headers;
}

export function useDepartments() {
  const { getToken, isLoaded, isSignedIn } = useAuth();
  const { scope, ready } = useQueryScope();

  return useQuery<Department[], Error>({
    queryKey: queryKeys.departments.list(scope),
    queryFn: async ({ signal }) => {
      const authHeader = await getAuthHeader(getToken, isLoaded, isSignedIn);
      const res = await apiRequest<Department[]>(
        `${API_BASE_URL}/api/v1/departments`,
        { headers: buildJsonHeaders(authHeader), signal },
        "Failed to load departments"
      );

      if (res.kind === "live") return res.data;
      if (res.kind === "http_error") {
        throw new ApiHttpError(res.status, res.code, res.message, res.body);
      }
      if (res.error instanceof ApiOfflineError) throw res.error;
      throw new ApiOfflineError("OFFLINE: FastAPI backend is unreachable.");
    },
    enabled: ready,
    staleTime: 1000 * 30,
    gcTime: USER_SCOPED_GC_TIME,
    retry: false,
  });
}

export function useCreateDepartment() {
  const queryClient = useQueryClient();
  const { getToken, isLoaded, isSignedIn } = useAuth();

  return useMutation<Department, Error, DepartmentCreateRequest>({
    mutationFn: async (payload) => {
      const authHeader = await getAuthHeader(getToken, isLoaded, isSignedIn);
      const res = await apiRequest<Department>(
        `${API_BASE_URL}/api/v1/departments`,
        {
          method: "POST",
          headers: buildJsonHeaders(authHeader),
          body: JSON.stringify(payload),
        },
        "Failed to create department"
      );

      if (res.kind === "live") return res.data;
      if (res.kind === "http_error") {
        throw new ApiHttpError(res.status, res.code, res.message, res.body);
      }
      throw new ApiOfflineError(
        "OFFLINE: FastAPI backend is offline; department could not be created."
      );
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: queryKeys.departments.all() });
      queryClient.invalidateQueries({ queryKey: queryKeys.onboarding.readinessAll() });
    },
  });
}

export function useDeleteDepartment() {
  const queryClient = useQueryClient();
  const { getToken, isLoaded, isSignedIn } = useAuth();

  return useMutation<{ status: string; id: string }, Error, string>({
    mutationFn: async (departmentId) => {
      const authHeader = await getAuthHeader(getToken, isLoaded, isSignedIn);
      const res = await apiRequest<{ status: string; id: string }>(
        `${API_BASE_URL}/api/v1/departments/${departmentId}`,
        {
          method: "DELETE",
          headers: buildJsonHeaders(authHeader),
        },
        "Failed to remove department"
      );

      if (res.kind === "live") return res.data;
      if (res.kind === "http_error") {
        throw new ApiHttpError(res.status, res.code, res.message, res.body);
      }
      throw new ApiOfflineError(
        "OFFLINE: FastAPI backend is offline; department could not be removed."
      );
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: queryKeys.departments.all() });
      queryClient.invalidateQueries({ queryKey: queryKeys.onboarding.readinessAll() });
    },
  });
}
