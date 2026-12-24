import fs from "node:fs";
import path from "node:path";
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, renderHook, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import DashboardPage from "@/app/(dashboard)/page";
import SettingsPage from "@/app/(dashboard)/settings/page";
import { Header } from "@/components/layout/header";
import * as backendStatusHook from "@/hooks/use-backend-status";
import * as connectorsHook from "@/hooks/use-connectors";
import * as currentUserHook from "@/hooks/use-current-user";
import * as onboardingHook from "@/hooks/use-onboarding";
import * as healthHook from "@/hooks/use-health";
import { ApiHttpError, ApiOfflineError } from "@/lib/api-request";
import { sendTestEmail } from "@/lib/api-client";
import { useConnectorStore } from "@/stores/connector-store";
import type { ConnectorResponse } from "@agentic-hr/contracts";

vi.mock("@clerk/nextjs", () => ({
  useAuth: () => ({
    isLoaded: true,
    isSignedIn: true,
    userId: "user_acme_1",
    orgId: "org_acme_1",
    getToken: vi.fn().mockResolvedValue("jwt-token"),
  }),
  OrganizationSwitcher: () => <div data-testid="org-switcher" />,
  UserButton: () => <div data-testid="user-btn" />,
}));

vi.mock("next/navigation", () => ({
  usePathname: () => "/",
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), refresh: vi.fn() }),
}));

vi.mock("@/hooks/use-health");

function createWrapper() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return function Wrapper({ children }: { children: React.ReactNode }) {
    return <QueryClientProvider client={qc}>{children}</QueryClientProvider>;
  };
}

function collectSourceFiles(dir: string, acc: string[] = []): string[] {
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      const normalized = full.replaceAll("\\", "/");
      if (normalized.endsWith("/src/test")) continue;
      collectSourceFiles(full, acc);
    } else if (/\.(ts|tsx)$/.test(entry.name)) {
      acc.push(full);
    }
  }
  return acc;
}

const BASE_CONNECTOR: ConnectorResponse = {
  id: "conn-1",
  tenant_id: "tenant-1",
  provider: "google",
  account_email: "owner@acme-tech.example",
  scopes: ["https://www.googleapis.com/auth/gmail.send"],
  status: "connected",
  is_read_only: false,
  jobs_paused: false,
  error_message: null,
  created_at: "2026-12-01T10:00:00Z",
  updated_at: "2026-12-01T10:00:00Z",
};

describe("P2-30: truthful offline/not-connected states & fail-closed access", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    useConnectorStore.getState().reset();
  });

  it("useBackendStatus sets isOffline=true and useFakeIntegrations=false when backend is offline", () => {
    vi.spyOn(healthHook, "useHealthQuery").mockReturnValue({
      data: undefined,
      isError: true,
      isFetching: false,
      refetch: vi.fn(),
    } as unknown as ReturnType<typeof healthHook.useHealthQuery>);

    const { result } = renderHook(() => backendStatusHook.useBackendStatus(), {
      wrapper: createWrapper(),
    });

    expect(result.current.status).toBe("offline");
    expect(result.current.isOffline).toBe(true);
    expect(result.current.isLive).toBe(false);
    expect(result.current.useFakeIntegrations).toBe(false);
  });

  it("useConnectors rejects with ApiOfflineError instead of returning a mock connector", async () => {
    vi.spyOn(globalThis, "fetch").mockRejectedValueOnce(new TypeError("Failed to fetch"));

    const { result } = renderHook(() => connectorsHook.useConnectors(), {
      wrapper: createWrapper(),
    });

    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.data).toBeUndefined();
    expect(result.current.error).toBeInstanceOf(ApiOfflineError);
  });

  it("selectPrimaryConnector picks connected status first, then newest updated_at", () => {
    const picked = connectorsHook.selectPrimaryConnector([
      {
        ...BASE_CONNECTOR,
        id: "old-revoked",
        status: "revoked",
        updated_at: "2026-12-20T00:00:00Z",
      },
      {
        ...BASE_CONNECTOR,
        id: "older-conn",
        status: "connected",
        updated_at: "2026-12-05T00:00:00Z",
      },
      {
        ...BASE_CONNECTOR,
        id: "newest-conn",
        status: "connected",
        updated_at: "2026-12-10T00:00:00Z",
      },
    ]);
    expect(picked?.id).toBe("newest-conn");
  });

  it("sendTestEmail rejects offline with ApiOfflineError (zero standby-simulator)", async () => {
    vi.spyOn(globalThis, "fetch").mockRejectedValueOnce(new TypeError("Failed to fetch"));
    await expect(sendTestEmail("owner@acme-tech.example")).rejects.toBeInstanceOf(ApiOfflineError);
  });

  it("DashboardPage renders em-dash unavailable counts and disables test email when offline", () => {
    vi.spyOn(backendStatusHook, "useBackendStatus").mockReturnValue({
      status: "offline",
      health: null,
      isLive: false,
      isOffline: true,
      isChecking: false,
      useFakeIntegrations: false,
      refetch: vi.fn(),
      isFetching: false,
    });
    vi.spyOn(currentUserHook, "useCurrentUser").mockReturnValue({
      data: undefined,
      isLoading: false,
      isError: true,
      error: new ApiOfflineError(),
    } as unknown as ReturnType<typeof currentUserHook.useCurrentUser>);
    vi.spyOn(onboardingHook, "useOnboardingReadiness").mockReturnValue({
      data: undefined,
      isLoading: false,
      isError: true,
      error: new ApiOfflineError(),
    } as unknown as ReturnType<typeof onboardingHook.useOnboardingReadiness>);

    render(<DashboardPage />, { wrapper: createWrapper() });

    expect(screen.getByRole("alert")).toHaveTextContent(
      /Can't reach the server\. Showing nothing rather than stale or sample data\./i
    );
    expect(screen.queryByText(/Synthetic Dataset/i)).not.toBeInTheDocument();
    expect(screen.queryByText("6 Policies")).not.toBeInTheDocument();
    expect(screen.queryByText("6 Accounts")).not.toBeInTheDocument();
    expect(screen.getAllByText("—").length).toBeGreaterThanOrEqual(4);
    expect(screen.getByRole("button", { name: /Send Test Email/i })).toBeDisabled();
  });

  it("SettingsPage renders explicit not_connected CTA, http_error with code, and fail-closed controls on unknown role", () => {
    vi.spyOn(backendStatusHook, "useBackendStatus").mockReturnValue({
      status: "live",
      health: null,
      isLive: true,
      isOffline: false,
      isChecking: false,
      useFakeIntegrations: false,
      refetch: vi.fn(),
      isFetching: false,
    });
    vi.spyOn(currentUserHook, "useCurrentUser").mockReturnValue({
      data: {
        user_id: "u1",
        clerk_user_id: "cu1",
        email: "owner@acme-tech.example",
        name: "Acme Owner",
        tenant_id: "t1",
        clerk_org_id: "org_1",
        tenant_name: "Acme Tech",
        role: "owner",
        is_hr_head: true,
        is_payroll_admin: false,
        permissions: ["owner"],
      },
      isLoading: false,
      isError: false,
      error: null,
    } as unknown as ReturnType<typeof currentUserHook.useCurrentUser>);
    vi.spyOn(connectorsHook, "useConnectors").mockReturnValue({
      data: [],
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    } as unknown as ReturnType<typeof connectorsHook.useConnectors>);

    const { rerender } = render(<SettingsPage />, { wrapper: createWrapper() });
    expect(screen.getByRole("button", { name: /Connect Google Workspace/i })).toBeInTheDocument();

    // HTTP error state with code
    vi.spyOn(connectorsHook, "useConnectors").mockReturnValue({
      data: undefined,
      isLoading: false,
      error: new ApiHttpError(503, "CONNECTOR_VAULT_DOWN", "Vault unreachable"),
      refetch: vi.fn(),
    } as unknown as ReturnType<typeof connectorsHook.useConnectors>);
    rerender(<SettingsPage />);
    expect(screen.getByText(/HTTP 503 · CONNECTOR_VAULT_DOWN/i)).toBeInTheDocument();

    // Unknown role hides/disables all privileged controls (never defaults to owner)
    vi.spyOn(currentUserHook, "useCurrentUser").mockReturnValue({
      data: {
        user_id: "u2",
        clerk_user_id: "cu2",
        email: "unknown@acme-tech.example",
        name: "Unknown Role",
        tenant_id: "t1",
        clerk_org_id: "org_1",
        tenant_name: "Acme Tech",
        role: "mystery_role",
        is_hr_head: false,
        is_payroll_admin: false,
        permissions: [],
      },
      isLoading: false,
      isError: false,
      error: null,
    } as unknown as ReturnType<typeof currentUserHook.useCurrentUser>);
    vi.spyOn(connectorsHook, "useConnectors").mockReturnValue({
      data: [BASE_CONNECTOR],
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    } as unknown as ReturnType<typeof connectorsHook.useConnectors>);
    rerender(<SettingsPage />);

    expect(screen.getByRole("switch", { name: "Toggle Read-Only Mode" })).toBeDisabled();
    expect(screen.getByRole("button", { name: /Refresh Token/i })).toBeDisabled();
    expect(screen.getByRole("button", { name: /Reconnect OAuth/i })).toBeDisabled();
    expect(screen.getByRole("button", { name: /Disconnect/i })).toBeDisabled();
  });

  it("Header never renders hardcoded acme-tech-01 fallback", () => {
    vi.spyOn(backendStatusHook, "useBackendStatus").mockReturnValue({
      status: "offline",
      health: null,
      isLive: false,
      isOffline: true,
      isChecking: false,
      useFakeIntegrations: false,
      refetch: vi.fn(),
      isFetching: false,
    });
    vi.spyOn(currentUserHook, "useCurrentUser").mockReturnValue({
      data: undefined,
      isLoading: false,
      isError: false,
      error: null,
    } as unknown as ReturnType<typeof currentUserHook.useCurrentUser>);

    const { container } = render(<Header />, { wrapper: createWrapper() });
    expect(container.textContent).not.toContain("acme-tech-01");
    expect(container.textContent).toContain("Offline");
  });

  it("static source scan bans DEFAULT_MOCK_CONNECTOR, standby-simulator, StandbyBanner, Synthetic Dataset, and acme-tech-01", () => {
    const srcRoot = path.resolve(import.meta.dirname, "..");
    const banned = [
      "DEFAULT_MOCK_CONNECTOR",
      "standby-simulator",
      "StandbyBanner",
      "Synthetic Dataset",
      "acme-tech-01",
    ];
    const hits: string[] = [];
    for (const file of collectSourceFiles(srcRoot)) {
      const content = fs.readFileSync(file, "utf8");
      const rel = path.relative(srcRoot, file).replaceAll("\\", "/");
      for (const token of banned) {
        if (content.includes(token)) {
          hits.push(`${rel}: ${token}`);
        }
      }
    }
    expect(hits).toEqual([]);
  });
});
