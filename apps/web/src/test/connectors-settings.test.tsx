import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, within } from "@testing-library/react";
import SettingsPage from "@/app/(dashboard)/settings/page";
import * as backendStatusHook from "@/hooks/use-backend-status";
import * as connectorsHook from "@/hooks/use-connectors";
import * as currentUserHook from "@/hooks/use-current-user";
import * as sheetsHook from "@/hooks/use-sheets-registry";
import * as securityHook from "@/hooks/use-tenant-security";
import { useConnectorStore } from "@/stores/connector-store";
import type { ConnectorResponse } from "@agentic-hr/contracts";

vi.mock("@/hooks/use-backend-status");
vi.mock("@/hooks/use-connectors", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/hooks/use-connectors")>();
  return {
    ...actual,
    useConnectors: vi.fn(),
    useToggleReadOnly: vi.fn(),
    useRefreshConnector: vi.fn(),
    useRevokeConnector: vi.fn(),
    useReconnectConnector: vi.fn(),
    useGoogleAuthorize: vi.fn(),
  };
});
vi.mock("@/hooks/use-current-user");
vi.mock("@/hooks/use-tenant-security");
vi.mock("@/hooks/use-sheets-registry");

type BackendStatusReturn = ReturnType<typeof backendStatusHook.useBackendStatus>;
type CurrentUserReturn = ReturnType<typeof currentUserHook.useCurrentUser>;
type ConnectorsReturn = ReturnType<typeof connectorsHook.useConnectors>;
type ToggleReturn = ReturnType<typeof connectorsHook.useToggleReadOnly>;
type RefreshReturn = ReturnType<typeof connectorsHook.useRefreshConnector>;
type RevokeReturn = ReturnType<typeof connectorsHook.useRevokeConnector>;
type ReconnectReturn = ReturnType<typeof connectorsHook.useReconnectConnector>;
type AuthorizeReturn = ReturnType<typeof connectorsHook.useGoogleAuthorize>;
type SheetsReturn = ReturnType<typeof sheetsHook.useTenantSpreadsheets>;
type ProvisionReturn = ReturnType<typeof sheetsHook.useProvisionSpreadsheets>;
type SecurityReturn = ReturnType<typeof securityHook.useTenantSecuritySettings>;
type UpdateSecurityReturn = ReturnType<typeof securityHook.useUpdateTenantSecuritySettings>;

describe("SettingsPage - Connector Subsystem UI (Truthful States)", () => {
  const mockToggleMutate = vi.fn();
  const mockRefreshMutate = vi.fn();
  const mockRevokeMutate = vi.fn();
  const mockReconnectMutate = vi.fn();
  const mockAuthorizeMutate = vi.fn();

  const baseConnector: ConnectorResponse = {
    id: "f63315da-87b3-4648-bb1f-eca593e60674",
    tenant_id: "b4ec4ca5-f07b-4f61-82a9-ab78b8252496",
    provider: "google",
    account_email: "owner@acme-tech.example",
    scopes: [
      "https://www.googleapis.com/auth/gmail.send",
      "https://www.googleapis.com/auth/drive.file",
      "https://www.googleapis.com/auth/calendar.events",
    ],
    status: "connected",
    is_read_only: false,
    jobs_paused: false,
    error_message: null,
    created_at: "2026-11-11T10:00:00Z",
    updated_at: "2026-11-11T10:00:00Z",
  };

  beforeEach(() => {
    vi.clearAllMocks();
    useConnectorStore.getState().reset();

    vi.spyOn(backendStatusHook, "useBackendStatus").mockReturnValue({
      status: "live",
      health: null,
      isLive: true,
      isOffline: false,
      isChecking: false,
      useFakeIntegrations: true,
      refetch: vi.fn(),
      isFetching: false,
    } as unknown as BackendStatusReturn);

    vi.spyOn(currentUserHook, "useCurrentUser").mockReturnValue({
      data: {
        user_id: "user-1",
        clerk_user_id: "clerk-1",
        email: "owner@acme-tech.example",
        name: "Acme Owner",
        tenant_id: "b4ec4ca5-f07b-4f61-82a9-ab78b8252496",
        clerk_org_id: "org_acme_example",
        tenant_name: "Acme Tech Solutions",
        role: "owner",
        is_hr_head: true,
        is_payroll_admin: true,
        permissions: ["all"],
        tenant_timezone: "Asia/Karachi",
        ui_locale: "en",
      },
      isLoading: false,
      isError: false,
      error: null,
    } as unknown as CurrentUserReturn);

    vi.spyOn(connectorsHook, "useConnectors").mockReturnValue({
      data: [baseConnector],
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    } as unknown as ConnectorsReturn);

    vi.spyOn(connectorsHook, "useToggleReadOnly").mockReturnValue({
      mutate: mockToggleMutate,
      isPending: false,
    } as unknown as ToggleReturn);

    vi.spyOn(connectorsHook, "useRefreshConnector").mockReturnValue({
      mutate: mockRefreshMutate,
      isPending: false,
    } as unknown as RefreshReturn);

    vi.spyOn(connectorsHook, "useRevokeConnector").mockReturnValue({
      mutate: mockRevokeMutate,
      isPending: false,
    } as unknown as RevokeReturn);

    vi.spyOn(connectorsHook, "useReconnectConnector").mockReturnValue({
      mutate: mockReconnectMutate,
      isPending: false,
    } as unknown as ReconnectReturn);

    vi.spyOn(connectorsHook, "useGoogleAuthorize").mockReturnValue({
      mutate: mockAuthorizeMutate,
      isPending: false,
    } as unknown as AuthorizeReturn);

    vi.spyOn(sheetsHook, "useTenantSpreadsheets").mockReturnValue({
      data: [],
      isLoading: false,
      isFetching: false,
      error: null,
      refetch: vi.fn(),
    } as unknown as SheetsReturn);

    vi.spyOn(sheetsHook, "useProvisionSpreadsheets").mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as ProvisionReturn);

    vi.spyOn(securityHook, "useTenantSecuritySettings").mockReturnValue({
      data: {
        tenant_id: "b4ec4ca5-f07b-4f61-82a9-ab78b8252496",
        maker_checker_enforced: true,
        updated_by: "user-1",
        updated_at: "2026-11-11T10:00:00Z",
      },
      isLoading: false,
      isFetching: false,
      error: null,
      refetch: vi.fn(),
    } as unknown as SecurityReturn);

    vi.spyOn(securityHook, "useUpdateTenantSecuritySettings").mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as UpdateSecurityReturn);
  });

  it("renders connected Google Workspace card with account email, scopes, and Connected badge", () => {
    render(<SettingsPage />);

    expect(screen.getByText("Google Workspace Connector (ADR 006)")).toBeInTheDocument();
    expect(screen.getByText("owner@acme-tech.example")).toBeInTheDocument();
    expect(screen.getByText("gmail.send")).toBeInTheDocument();
    expect(screen.getByText("drive.file")).toBeInTheDocument();
    expect(screen.getByText("calendar.events")).toBeInTheDocument();
    expect(screen.getByText("Connected")).toBeInTheDocument();

    const switchBtn = screen.getByRole("switch", { name: "Toggle Read-Only Mode" });
    expect(switchBtn).toHaveAttribute("aria-checked", "false");
    expect(screen.queryByText("Read-Only Active")).not.toBeInTheDocument();
  });

  it("renders Read-Only Active badge and checked toggle state when is_read_only is true", () => {
    vi.spyOn(connectorsHook, "useConnectors").mockReturnValue({
      data: [{ ...baseConnector, is_read_only: true }],
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    } as unknown as ConnectorsReturn);

    render(<SettingsPage />);

    expect(screen.getByText("Read-Only Active")).toBeInTheDocument();
    const switchBtn = screen.getByRole("switch", { name: "Toggle Read-Only Mode" });
    expect(switchBtn).toHaveAttribute("aria-checked", "true");
  });

  it("renders Needs Reconnect badge and alert panel when status is needs_reconnect", () => {
    vi.spyOn(connectorsHook, "useConnectors").mockReturnValue({
      data: [{ ...baseConnector, status: "needs_reconnect", jobs_paused: true }],
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    } as unknown as ConnectorsReturn);

    render(<SettingsPage />);

    expect(screen.getAllByText("Needs Reconnect").length).toBeGreaterThanOrEqual(1);
    const alert = screen.getByRole("alert");
    expect(alert).toHaveTextContent("Authentication expired (401 / invalid_grant)");
    expect(alert).toHaveTextContent("Automated outbound email jobs are paused");
  });

  it("renders Revoked badge when connector status is revoked", () => {
    vi.spyOn(connectorsHook, "useConnectors").mockReturnValue({
      data: [{ ...baseConnector, status: "revoked" }],
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    } as unknown as ConnectorsReturn);

    render(<SettingsPage />);

    expect(screen.getAllByText("Revoked").length).toBeGreaterThanOrEqual(1);
  });

  it("clicking the read-only toggle triggers the toggleReadOnly mutation", () => {
    render(<SettingsPage />);

    const switchBtn = screen.getByRole("switch", { name: "Toggle Read-Only Mode" });
    fireEvent.click(switchBtn);

    expect(mockToggleMutate).toHaveBeenCalledTimes(1);
    expect(mockToggleMutate).toHaveBeenCalledWith(
      { credentialId: baseConnector.id, isReadOnly: true },
      expect.any(Object)
    );
  });

  it("clicking Refresh Token button triggers the refresh mutation", () => {
    render(<SettingsPage />);

    const refreshBtn = screen.getByRole("button", { name: /Refresh Token/i });
    fireEvent.click(refreshBtn);

    expect(mockRefreshMutate).toHaveBeenCalledTimes(1);
    expect(mockRefreshMutate).toHaveBeenCalledWith(baseConnector.id, expect.any(Object));
  });

  it("renders Refreshing... loading state when refresh mutation is pending", () => {
    vi.spyOn(connectorsHook, "useRefreshConnector").mockReturnValue({
      mutate: mockRefreshMutate,
      isPending: true,
    } as unknown as RefreshReturn);

    render(<SettingsPage />);
    expect(screen.getByText("Refreshing...")).toBeInTheDocument();
  });

  it("clicking Disconnect opens Radix ConfirmDialog, Cancel aborts, and Confirm triggers revoke mutation", async () => {
    render(<SettingsPage />);

    const disconnectBtn = screen.getByRole("button", { name: /^Disconnect$/i });
    fireEvent.click(disconnectBtn);

    const dialog = await screen.findByRole("alertdialog", {
      name: /Disconnect Google Workspace Connector/i,
    });
    expect(within(dialog).getByText(/Outbound automations will be paused/i)).toBeInTheDocument();

    // Cancel aborts mutation and closes dialog
    fireEvent.click(within(dialog).getByRole("button", { name: /^Cancel$/i }));
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
    expect(mockRevokeMutate).not.toHaveBeenCalled();

    // Re-open and confirm triggers revoke mutation
    fireEvent.click(disconnectBtn);
    const confirmDialog = await screen.findByRole("alertdialog", {
      name: /Disconnect Google Workspace Connector/i,
    });
    fireEvent.click(within(confirmDialog).getByRole("button", { name: /^Disconnect$/i }));

    expect(mockRevokeMutate).toHaveBeenCalledTimes(1);
    expect(mockRevokeMutate).toHaveBeenCalledWith(baseConnector.id, expect.any(Object));
  });

  it("clicking Reconnect OAuth triggers reconnect mutation", () => {
    render(<SettingsPage />);

    const reconnectBtn = screen.getByRole("button", { name: /Reconnect OAuth/i });
    fireEvent.click(reconnectBtn);

    expect(mockReconnectMutate).toHaveBeenCalledTimes(1);
    expect(mockReconnectMutate).toHaveBeenCalledWith(baseConnector.id, expect.any(Object));
  });

  it("guarantees no raw or encrypted tokens are rendered in the HTML", () => {
    const { container } = render(<SettingsPage />);
    const html = container.innerHTML;

    expect(html).not.toContain("access_token");
    expect(html).not.toContain("refresh_token");
    expect(html).not.toContain("ya29.");
    expect(html).not.toContain("AES-256-GCM$");
  });

  it("displays ADR 007 4-tier routing matrix and surfaces 401 refresh error without fabricating success", () => {
    mockRefreshMutate.mockImplementation((_id, options) => {
      options?.onError?.(new Error("CONNECTOR_AUTH_EXPIRED: invalid_grant"));
    });

    render(<SettingsPage />);

    expect(screen.getByText(/ADR 007: 4-Tier Routing/i)).toBeInTheDocument();
    expect(screen.getByText(/private tier \(fail-closed\)/i)).toBeInTheDocument();

    const refreshBtn = screen.getByRole("button", { name: /Refresh Token/i });
    fireEvent.click(refreshBtn);

    expect(screen.getByRole("alert")).toHaveTextContent("CONNECTOR_AUTH_EXPIRED: invalid_grant");
    expect(
      screen.queryByText(/OAuth access token refreshed successfully/i)
    ).not.toBeInTheDocument();
  });
});
