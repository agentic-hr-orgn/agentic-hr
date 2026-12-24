"use client";

import { useAuth } from "@clerk/nextjs";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type {
  ConnectorResponse,
  ConnectDirectRequest,
  ReadOnlyToggleRequest,
} from "@agentic-hr/contracts";
import { useHydrated } from "@/hooks/use-hydrated";
import { useQueryScope } from "@/hooks/use-query-scope";
import { ApiHttpError, ApiOfflineError, apiRequest } from "@/lib/api-request";
import { getAuthHeader } from "@/lib/auth-header";
import { API_BASE_URL } from "@/lib/platform";
import { queryKeys, USER_SCOPED_GC_TIME } from "@/lib/query-keys";
import { useConnectorStore } from "@/stores/connector-store";

function buildHeaders(authHeader: string | null): Record<string, string> {
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  if (authHeader) {
    headers.Authorization = authHeader;
  }
  return headers;
}

function getConnectorTimestamp(connector: ConnectorResponse): number {
  const raw = connector.updated_at || connector.created_at;
  if (!raw) return 0;
  const ts = Date.parse(raw);
  return Number.isNaN(ts) ? 0 : ts;
}

/**
 * Deterministically picks the primary connector without relying on personal email addresses:
 * prefers `status === "connected"`, then newest `updated_at` / `created_at`.
 */
export function selectPrimaryConnector(
  connectors: ConnectorResponse[] | null | undefined
): ConnectorResponse | null {
  if (!connectors || connectors.length === 0) return null;
  const sorted = [...connectors].sort((a, b) => {
    const aConnected = a.status === "connected" ? 1 : 0;
    const bConnected = b.status === "connected" ? 1 : 0;
    if (aConnected !== bConnected) return bConnected - aConnected;
    return getConnectorTimestamp(b) - getConnectorTimestamp(a);
  });
  return sorted[0];
}

function upsertConnectorInList(
  existing: ConnectorResponse[] | undefined,
  updated: ConnectorResponse
): ConnectorResponse[] {
  if (!existing || existing.length === 0) return [updated];
  const found = existing.some((item) => item.id === updated.id);
  const next = found
    ? existing.map((item) => (item.id === updated.id ? updated : item))
    : [updated, ...existing];
  const primary = selectPrimaryConnector(next);
  if (!primary) return next;
  return [primary, ...next.filter((item) => item.id !== primary.id)];
}

export function useConnectors() {
  const hydrated = useHydrated();
  const { getToken, isLoaded, isSignedIn } = useAuth();
  const { scope, ready } = useQueryScope();

  const query = useQuery<ConnectorResponse[], Error>({
    queryKey: queryKeys.connectors.list(scope),
    queryFn: async ({ signal }) => {
      const authHeader = await getAuthHeader(getToken, isLoaded, isSignedIn);
      const res = await apiRequest<ConnectorResponse[]>(
        `${API_BASE_URL}/api/v1/connectors`,
        { headers: buildHeaders(authHeader), signal },
        "Failed to load connectors"
      );

      if (res.kind === "live") {
        if (res.data && res.data.length > 0) {
          const primary = selectPrimaryConnector(res.data);
          if (!primary) return [];
          return [primary, ...res.data.filter((c) => c.id !== primary.id)];
        }
        return [];
      }

      if (res.kind === "http_error") {
        throw new ApiHttpError(res.status, res.code, res.message, res.body);
      }

      if (res.error instanceof ApiOfflineError) throw res.error;
      throw new ApiOfflineError(
        "OFFLINE: Can't reach the server to load Google Workspace connectors."
      );
    },
    enabled: hydrated && ready,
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

export function useToggleReadOnly() {
  const queryClient = useQueryClient();
  const { getToken, isLoaded, isSignedIn } = useAuth();
  const { scope } = useQueryScope();

  return useMutation<ConnectorResponse, Error, { credentialId: string; isReadOnly: boolean }>({
    mutationFn: async ({ credentialId, isReadOnly }) => {
      const authHeader = await getAuthHeader(getToken, isLoaded, isSignedIn);
      const payload: ReadOnlyToggleRequest = { is_read_only: isReadOnly };
      const res = await apiRequest<ConnectorResponse>(
        `${API_BASE_URL}/api/v1/connectors/${credentialId}/read-only`,
        {
          method: "PATCH",
          headers: buildHeaders(authHeader),
          body: JSON.stringify(payload),
        },
        "Failed to toggle Read-Only Mode"
      );

      if (res.kind === "live") {
        const updated = res.data;
        const msg = updated.is_read_only
          ? "Read-Only Mode enabled. Outbound write operations (send email) are blocked."
          : "Read-Only Mode disabled. Outbound write operations are active.";
        useConnectorStore.getState().setErrorMessage(null);
        useConnectorStore.getState().setBannerMessage(msg);
        queryClient.setQueryData<ConnectorResponse[]>(queryKeys.connectors.list(scope), (prev) =>
          upsertConnectorInList(prev, updated)
        );
        void queryClient.invalidateQueries({ queryKey: queryKeys.connectors.all() });
        return updated;
      }

      if (res.kind === "http_error") {
        useConnectorStore.getState().setBannerMessage(null);
        useConnectorStore.getState().setErrorMessage(res.message);
        throw new ApiHttpError(res.status, res.code, res.message, res.body);
      }

      const offlineErr =
        res.error instanceof ApiOfflineError
          ? res.error
          : new ApiOfflineError(
              "OFFLINE: FastAPI backend is unreachable; Read-Only Mode was not changed."
            );
      useConnectorStore.getState().setBannerMessage(null);
      useConnectorStore.getState().setErrorMessage(offlineErr.message);
      throw offlineErr;
    },
  });
}

export function useRefreshConnector() {
  const queryClient = useQueryClient();
  const { getToken, isLoaded, isSignedIn } = useAuth();
  const { scope } = useQueryScope();

  return useMutation<ConnectorResponse, Error, string>({
    mutationFn: async (credentialId: string) => {
      const authHeader = await getAuthHeader(getToken, isLoaded, isSignedIn);
      const res = await apiRequest<ConnectorResponse>(
        `${API_BASE_URL}/api/v1/connectors/${credentialId}/refresh`,
        {
          method: "POST",
          headers: buildHeaders(authHeader),
        },
        "Failed to refresh OAuth token"
      );

      if (res.kind === "live") {
        const updated = res.data;
        useConnectorStore.getState().setErrorMessage(null);
        useConnectorStore
          .getState()
          .setBannerMessage("OAuth access token refreshed successfully (+1h expiry).");
        queryClient.setQueryData<ConnectorResponse[]>(queryKeys.connectors.list(scope), (prev) =>
          upsertConnectorInList(prev, updated)
        );
        void queryClient.invalidateQueries({ queryKey: queryKeys.connectors.all() });
        return updated;
      }

      if (res.kind === "http_error") {
        useConnectorStore.getState().setBannerMessage(null);
        useConnectorStore.getState().setErrorMessage(res.message);
        if (res.status === 401 || res.message.includes("CONNECTOR_AUTH_EXPIRED")) {
          queryClient.setQueryData<ConnectorResponse[]>(queryKeys.connectors.list(scope), (prev) =>
            (prev ?? []).map((item) =>
              item.id === credentialId
                ? {
                    ...item,
                    status: "needs_reconnect",
                    jobs_paused: true,
                    error_message: res.message,
                    updated_at: new Date().toISOString(),
                  }
                : item
            )
          );
          void queryClient.invalidateQueries({ queryKey: queryKeys.connectors.all() });
        }
        throw new ApiHttpError(res.status, res.code, res.message, res.body);
      }

      const offlineErr =
        res.error instanceof ApiOfflineError
          ? res.error
          : new ApiOfflineError(
              "OFFLINE: FastAPI backend is unreachable; token was not refreshed."
            );
      useConnectorStore.getState().setBannerMessage(null);
      useConnectorStore.getState().setErrorMessage(offlineErr.message);
      throw offlineErr;
    },
  });
}

export function useRevokeConnector() {
  const queryClient = useQueryClient();
  const { getToken, isLoaded, isSignedIn } = useAuth();
  const { scope } = useQueryScope();

  return useMutation<{ status: string; id: string }, Error, string>({
    mutationFn: async (credentialId: string) => {
      const authHeader = await getAuthHeader(getToken, isLoaded, isSignedIn);
      const res = await apiRequest<{ status: string; id: string }>(
        `${API_BASE_URL}/api/v1/connectors/${credentialId}`,
        {
          method: "DELETE",
          headers: buildHeaders(authHeader),
        },
        "Failed to disconnect connector"
      );

      if (res.kind === "live") {
        useConnectorStore.getState().setErrorMessage(null);
        useConnectorStore
          .getState()
          .setBannerMessage("Google Workspace connector disconnected. Status set to Revoked.");
        queryClient.setQueryData<ConnectorResponse[]>(queryKeys.connectors.list(scope), (prev) =>
          (prev ?? []).map((item) =>
            item.id === credentialId
              ? {
                  ...item,
                  status: "revoked",
                  jobs_paused: true,
                  updated_at: new Date().toISOString(),
                }
              : item
          )
        );
        void queryClient.invalidateQueries({ queryKey: queryKeys.connectors.all() });
        return { status: "revoked", id: credentialId };
      }

      if (res.kind === "http_error") {
        useConnectorStore.getState().setBannerMessage(null);
        useConnectorStore.getState().setErrorMessage(res.message);
        throw new ApiHttpError(res.status, res.code, res.message, res.body);
      }

      const offlineErr =
        res.error instanceof ApiOfflineError
          ? res.error
          : new ApiOfflineError(
              "OFFLINE: FastAPI backend is unreachable; connector was not disconnected."
            );
      useConnectorStore.getState().setBannerMessage(null);
      useConnectorStore.getState().setErrorMessage(offlineErr.message);
      throw offlineErr;
    },
  });
}

export function useReconnectConnector() {
  const queryClient = useQueryClient();
  const { getToken, isLoaded, isSignedIn } = useAuth();
  const { scope } = useQueryScope();

  return useMutation<ConnectorResponse, Error, string>({
    mutationFn: async (credentialId: string) => {
      const authHeader = await getAuthHeader(getToken, isLoaded, isSignedIn);
      const res = await apiRequest<ConnectorResponse>(
        `${API_BASE_URL}/api/v1/connectors/${credentialId}/reconnect`,
        {
          method: "POST",
          headers: buildHeaders(authHeader),
        },
        "Failed to reconnect connector"
      );

      if (res.kind === "live") {
        const updated = res.data;
        useConnectorStore.getState().setErrorMessage(null);
        useConnectorStore
          .getState()
          .setBannerMessage("Google Workspace connector reconnected successfully.");
        queryClient.setQueryData<ConnectorResponse[]>(queryKeys.connectors.list(scope), (prev) =>
          upsertConnectorInList(prev, updated)
        );
        void queryClient.invalidateQueries({ queryKey: queryKeys.connectors.all() });
        return updated;
      }

      if (res.kind === "http_error") {
        const authUrl =
          typeof res.body?.authorization_url === "string"
            ? res.body.authorization_url
            : typeof (res.body?.error as Record<string, unknown> | undefined)?.authorization_url ===
                "string"
              ? String((res.body?.error as Record<string, unknown>).authorization_url)
              : null;

        if (res.status === 409 && res.code === "OAUTH_REAUTH_REQUIRED" && authUrl) {
          if (typeof window !== "undefined") {
            window.location.assign(authUrl);
          }
          throw new ApiHttpError(res.status, res.code, res.message, res.body);
        }

        useConnectorStore.getState().setBannerMessage(null);
        useConnectorStore.getState().setErrorMessage(res.message);
        throw new ApiHttpError(res.status, res.code, res.message, res.body);
      }

      const offlineErr =
        res.error instanceof ApiOfflineError
          ? res.error
          : new ApiOfflineError(
              "OFFLINE: FastAPI backend is unreachable; connector could not be reconnected."
            );
      useConnectorStore.getState().setBannerMessage(null);
      useConnectorStore.getState().setErrorMessage(offlineErr.message);
      throw offlineErr;
    },
  });
}

export function useGoogleAuthorize() {
  const { getToken, isLoaded, isSignedIn } = useAuth();

  return useMutation<{ authorization_url: string }, Error, void>({
    mutationFn: async () => {
      const authHeader = await getAuthHeader(getToken, isLoaded, isSignedIn);
      const res = await apiRequest<{ authorization_url: string }>(
        `${API_BASE_URL}/api/v1/connectors/google/oauth/authorize`,
        { headers: buildHeaders(authHeader) },
        "Failed to get authorization URL"
      );

      if (res.kind === "live") {
        return res.data;
      }
      if (res.kind === "http_error") {
        throw new ApiHttpError(res.status, res.code, res.message, res.body);
      }
      if (res.error instanceof ApiOfflineError) throw res.error;
      throw new ApiOfflineError(
        "OFFLINE: FastAPI backend is offline; cannot start OAuth authorization."
      );
    },
  });
}

export function useConnectDirect() {
  const queryClient = useQueryClient();
  const { getToken, isLoaded, isSignedIn } = useAuth();

  return useMutation<ConnectorResponse, Error, ConnectDirectRequest>({
    mutationFn: async (payload: ConnectDirectRequest) => {
      const authHeader = await getAuthHeader(getToken, isLoaded, isSignedIn);
      const res = await apiRequest<ConnectorResponse>(
        `${API_BASE_URL}/api/v1/connectors/google/connect`,
        {
          method: "POST",
          headers: buildHeaders(authHeader),
          body: JSON.stringify(payload),
        },
        "Failed to connect credentials"
      );

      if (res.kind === "live") {
        return res.data;
      }
      if (res.kind === "http_error") {
        throw new ApiHttpError(res.status, res.code, res.message, res.body);
      }
      if (res.error instanceof ApiOfflineError) throw res.error;
      throw new ApiOfflineError("OFFLINE: FastAPI backend is offline; cannot connect credentials.");
    },
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.connectors.all() });
    },
  });
}
