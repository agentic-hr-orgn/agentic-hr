"use client";

import { useAuth } from "@clerk/nextjs";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type {
  EmployeeCreateRequest,
  EmployeeDocument,
  EmployeeListResponse,
  EmployeeProfile,
  EmployeeUpdateRequest,
  OrgChartResponse,
} from "@agentic-hr/contracts";
import { useQueryScope } from "@/hooks/use-query-scope";
import {
  ApiHttpError,
  ApiOfflineError,
  apiDownloadBlob,
  apiRequest,
  isAbortError,
  triggerBrowserBlobDownload,
  UPLOAD_DOWNLOAD_TIMEOUT_MS,
} from "@/lib/api-request";
import { getAuthHeader } from "@/lib/auth-header";
import { API_BASE_URL } from "@/lib/platform";
import { queryKeys, USER_SCOPED_GC_TIME } from "@/lib/query-keys";

export interface EmployeeListParams {
  search?: string;
  departmentId?: string;
  status?: string;
  employmentType?: string;
  page?: number;
  pageSize?: number;
  enabled?: boolean;
}

function buildHeaders(authHeader: string | null, json = false): Record<string, string> {
  const headers: Record<string, string> = {};
  if (json) {
    headers["Content-Type"] = "application/json";
  }
  if (authHeader) {
    headers.Authorization = authHeader;
  }
  return headers;
}

export function useEmployees(params: EmployeeListParams = {}) {
  const { getToken, isLoaded, isSignedIn } = useAuth();
  const { scope, ready } = useQueryScope();
  const {
    search = "",
    departmentId = "",
    status = "",
    employmentType = "",
    page = 1,
    pageSize = 15,
    enabled = true,
  } = params;

  return useQuery<EmployeeListResponse, Error>({
    queryKey: queryKeys.employees.list(scope, {
      search,
      departmentId,
      status,
      employmentType,
      page,
      pageSize,
    }),
    queryFn: async ({ signal }) => {
      const authHeader = await getAuthHeader(getToken, isLoaded, isSignedIn);
      const url = new URL(`${API_BASE_URL}/api/v1/employees`);
      if (search.trim()) url.searchParams.set("search", search.trim());
      if (departmentId) url.searchParams.set("department_id", departmentId);
      if (status) url.searchParams.set("status", status);
      if (employmentType) url.searchParams.set("employment_type", employmentType);
      url.searchParams.set("page", String(page));
      url.searchParams.set("page_size", String(pageSize));

      const res = await apiRequest<EmployeeListResponse>(
        url.toString(),
        { headers: buildHeaders(authHeader, true), signal },
        "Failed to load employees"
      );

      if (res.kind === "live") return res.data;
      if (res.kind === "http_error") {
        throw new ApiHttpError(res.status, res.code, res.message, res.body);
      }
      if (isAbortError(res.error) || res.error instanceof ApiOfflineError) throw res.error;
      throw new ApiOfflineError("OFFLINE: FastAPI backend is unreachable.");
    },
    enabled: ready && enabled,
    staleTime: 1000 * 30,
    gcTime: USER_SCOPED_GC_TIME,
    retry: false,
  });
}

export function useEmployeeProfile(employeeId: string | null) {
  const { getToken, isLoaded, isSignedIn } = useAuth();
  const { scope, ready } = useQueryScope();

  return useQuery<EmployeeProfile, Error>({
    queryKey: queryKeys.employees.profile(scope, employeeId),
    queryFn: async ({ signal }) => {
      if (!employeeId) throw new Error("Employee ID required");
      const authHeader = await getAuthHeader(getToken, isLoaded, isSignedIn);
      const res = await apiRequest<EmployeeProfile>(
        `${API_BASE_URL}/api/v1/employees/${employeeId}`,
        { headers: buildHeaders(authHeader, true), signal },
        "Failed to load employee profile"
      );

      if (res.kind === "live") return res.data;
      if (res.kind === "http_error") {
        throw new ApiHttpError(res.status, res.code, res.message, res.body);
      }
      if (isAbortError(res.error) || res.error instanceof ApiOfflineError) throw res.error;
      throw new ApiOfflineError("OFFLINE: FastAPI backend is unreachable.");
    },
    enabled: ready && Boolean(employeeId),
    staleTime: 1000 * 15,
    gcTime: USER_SCOPED_GC_TIME,
    retry: false,
  });
}

export function useCreateEmployee() {
  const queryClient = useQueryClient();
  const { getToken, isLoaded, isSignedIn } = useAuth();

  return useMutation<EmployeeProfile, Error, EmployeeCreateRequest>({
    mutationFn: async (payload) => {
      const authHeader = await getAuthHeader(getToken, isLoaded, isSignedIn);
      const res = await apiRequest<EmployeeProfile>(
        `${API_BASE_URL}/api/v1/employees`,
        {
          method: "POST",
          headers: buildHeaders(authHeader, true),
          body: JSON.stringify(payload),
        },
        "Failed to create employee"
      );

      if (res.kind === "live") return res.data;
      if (res.kind === "http_error") {
        throw new ApiHttpError(res.status, res.code, res.message, res.body);
      }
      if (isAbortError(res.error) || res.error instanceof ApiOfflineError) throw res.error;
      throw new ApiOfflineError(
        "OFFLINE: FastAPI backend is offline; employee could not be created."
      );
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: queryKeys.employees.all() });
      queryClient.invalidateQueries({ queryKey: queryKeys.employees.orgChartAll() });
      queryClient.invalidateQueries({ queryKey: queryKeys.departments.all() });
      queryClient.invalidateQueries({ queryKey: queryKeys.leave.balancesAll() });
      queryClient.invalidateQueries({ queryKey: queryKeys.onboarding.readinessAll() });
    },
  });
}

export function useUpdateEmployee() {
  const queryClient = useQueryClient();
  const { getToken, isLoaded, isSignedIn } = useAuth();
  const { scope } = useQueryScope();

  return useMutation<
    EmployeeProfile,
    Error,
    { employeeId: string; payload: EmployeeUpdateRequest }
  >({
    mutationFn: async ({ employeeId, payload }) => {
      const authHeader = await getAuthHeader(getToken, isLoaded, isSignedIn);
      const res = await apiRequest<EmployeeProfile>(
        `${API_BASE_URL}/api/v1/employees/${employeeId}`,
        {
          method: "PATCH",
          headers: buildHeaders(authHeader, true),
          body: JSON.stringify(payload),
        },
        "Failed to update employee"
      );

      if (res.kind === "live") return res.data;
      if (res.kind === "http_error") {
        throw new ApiHttpError(res.status, res.code, res.message, res.body);
      }
      if (isAbortError(res.error) || res.error instanceof ApiOfflineError) throw res.error;
      throw new ApiOfflineError(
        "OFFLINE: FastAPI backend is offline; employee updates could not be saved."
      );
    },
    onSuccess: (_updated, variables) => {
      queryClient.invalidateQueries({ queryKey: queryKeys.employees.all() });
      queryClient.invalidateQueries({ queryKey: queryKeys.employees.profilesAll() });
      queryClient.invalidateQueries({
        queryKey: queryKeys.employees.profile(scope, variables.employeeId),
      });
      queryClient.invalidateQueries({ queryKey: queryKeys.employees.orgChartAll() });
      queryClient.invalidateQueries({ queryKey: queryKeys.departments.all() });
    },
  });
}

export function useOrgChart(enabled = true) {
  const { getToken, isLoaded, isSignedIn } = useAuth();
  const { scope, ready } = useQueryScope();

  return useQuery<OrgChartResponse, Error>({
    queryKey: queryKeys.employees.orgChart(scope),
    queryFn: async ({ signal }) => {
      const authHeader = await getAuthHeader(getToken, isLoaded, isSignedIn);
      const res = await apiRequest<OrgChartResponse>(
        `${API_BASE_URL}/api/v1/employees/org-chart`,
        { headers: buildHeaders(authHeader, true), signal },
        "Failed to load organization chart"
      );

      if (res.kind === "live") return res.data;
      if (res.kind === "http_error") {
        throw new ApiHttpError(res.status, res.code, res.message, res.body);
      }
      if (isAbortError(res.error) || res.error instanceof ApiOfflineError) throw res.error;
      throw new ApiOfflineError("OFFLINE: FastAPI backend is unreachable.");
    },
    enabled: ready && enabled,
    staleTime: 1000 * 30,
    gcTime: USER_SCOPED_GC_TIME,
    retry: false,
  });
}

export function useEmployeeDocuments(employeeId: string | null) {
  const { getToken, isLoaded, isSignedIn } = useAuth();
  const { scope, ready } = useQueryScope();

  return useQuery<EmployeeDocument[], Error>({
    queryKey: queryKeys.employees.documents(scope, employeeId),
    queryFn: async ({ signal }) => {
      if (!employeeId) throw new Error("Employee ID required");
      const authHeader = await getAuthHeader(getToken, isLoaded, isSignedIn);
      const res = await apiRequest<EmployeeDocument[]>(
        `${API_BASE_URL}/api/v1/employees/${employeeId}/documents`,
        { headers: buildHeaders(authHeader, true), signal },
        "Failed to load employee documents"
      );

      if (res.kind === "live") return res.data;
      if (res.kind === "http_error") {
        throw new ApiHttpError(res.status, res.code, res.message, res.body);
      }
      if (isAbortError(res.error) || res.error instanceof ApiOfflineError) throw res.error;
      throw new ApiOfflineError("OFFLINE: FastAPI backend is unreachable.");
    },
    enabled: ready && Boolean(employeeId),
    staleTime: 1000 * 15,
    gcTime: USER_SCOPED_GC_TIME,
    retry: false,
  });
}

export interface UploadEmployeeDocumentInput {
  file: File;
  documentType: "cnic" | "contract" | "certificate" | "other";
  title?: string;
  expiryDate?: string;
}

export function useUploadEmployeeDocument(employeeId: string) {
  const queryClient = useQueryClient();
  const { getToken, isLoaded, isSignedIn } = useAuth();

  return useMutation<EmployeeDocument, Error, UploadEmployeeDocumentInput>({
    mutationFn: async ({ file, documentType, title, expiryDate }) => {
      const authHeader = await getAuthHeader(getToken, isLoaded, isSignedIn);
      const formData = new FormData();
      formData.append("file", file);
      formData.append("document_type", documentType);
      if (title && title.trim()) {
        formData.append("title", title.trim());
      }
      if (expiryDate && expiryDate.trim()) {
        formData.append("expiry_date", expiryDate.trim());
      }

      const res = await apiRequest<EmployeeDocument>(
        `${API_BASE_URL}/api/v1/employees/${employeeId}/documents`,
        {
          method: "POST",
          headers: buildHeaders(authHeader, false),
          body: formData,
        },
        "Failed to upload employee document",
        { timeoutMs: UPLOAD_DOWNLOAD_TIMEOUT_MS }
      );

      if (res.kind === "live") return res.data;
      if (res.kind === "http_error") {
        throw new ApiHttpError(res.status, res.code, res.message, res.body);
      }
      if (isAbortError(res.error) || res.error instanceof ApiOfflineError) throw res.error;
      throw new ApiOfflineError(
        "OFFLINE: FastAPI backend is offline; document upload cannot proceed."
      );
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: queryKeys.employees.documentsAll() });
    },
  });
}

export function useDownloadEmployeeDocument() {
  const { getToken, isLoaded, isSignedIn } = useAuth();

  return useMutation<
    { filename: string },
    Error,
    { employeeId: string; documentId: string; fileName?: string }
  >({
    mutationFn: async ({ employeeId, documentId, fileName }) => {
      const authHeader = await getAuthHeader(getToken, isLoaded, isSignedIn);
      const res = await apiDownloadBlob(
        `${API_BASE_URL}/api/v1/employees/${employeeId}/documents/${documentId}/download`,
        { headers: buildHeaders(authHeader, false) },
        "Failed to download employee document",
        { timeoutMs: UPLOAD_DOWNLOAD_TIMEOUT_MS }
      );

      if (res.kind === "live") {
        const resolvedName = res.data.filename || fileName || "employee_document";
        triggerBrowserBlobDownload(res.data.blob, resolvedName);
        return { filename: resolvedName };
      }
      if (res.kind === "http_error") {
        throw new ApiHttpError(res.status, res.code, res.message, res.body);
      }
      if (isAbortError(res.error) || res.error instanceof ApiOfflineError) throw res.error;
      throw new ApiOfflineError(
        "OFFLINE: FastAPI backend is offline; document could not be downloaded."
      );
    },
  });
}

export function useDeleteEmployeeDocument(employeeId: string) {
  const queryClient = useQueryClient();
  const { getToken, isLoaded, isSignedIn } = useAuth();

  return useMutation<{ status: string; id: string }, Error, string>({
    mutationFn: async (documentId) => {
      const authHeader = await getAuthHeader(getToken, isLoaded, isSignedIn);
      const res = await apiRequest<{ status: string; id: string }>(
        `${API_BASE_URL}/api/v1/employees/${employeeId}/documents/${documentId}`,
        {
          method: "DELETE",
          headers: buildHeaders(authHeader, true),
        },
        "Failed to delete employee document"
      );

      if (res.kind === "live") return res.data;
      if (res.kind === "http_error") {
        throw new ApiHttpError(res.status, res.code, res.message, res.body);
      }
      if (isAbortError(res.error) || res.error instanceof ApiOfflineError) throw res.error;
      throw new ApiOfflineError(
        "OFFLINE: FastAPI backend is offline; document could not be deleted."
      );
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: queryKeys.employees.documentsAll() });
    },
  });
}
