import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import SettingsPage from "@/app/(dashboard)/settings/page";
import { SecurityTab } from "@/components/settings/security-tab";
import * as backendStatusHook from "@/hooks/use-backend-status";
import * as connectorsHook from "@/hooks/use-connectors";
import * as currentUserHook from "@/hooks/use-current-user";
import * as sheetsHook from "@/hooks/use-sheets-registry";
import * as securityHook from "@/hooks/use-tenant-security";
import { ApiHttpError, ApiOfflineError } from "@/lib/api-request";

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

type CurrentUserReturn = ReturnType<typeof currentUserHook.useCurrentUser>;
type BackendStatusReturn = ReturnType<typeof backendStatusHook.useBackendStatus>;
type ConnectorsReturn = ReturnType<typeof connectorsHook.useConnectors>;
type SecurityReturn = ReturnType<typeof securityHook.useTenantSecuritySettings>;
type UpdateSecurityReturn = ReturnType<typeof securityHook.useUpdateTenantSecuritySettings>;
type SheetsReturn = ReturnType<typeof sheetsHook.useTenantSpreadsheets>;
type ProvisionReturn = ReturnType<typeof sheetsHook.useProvisionSpreadsheets>;

function mockUser(role: "owner" | "manager" | "employee", isHrHead = false) {
  vi.spyOn(currentUserHook, "useCurrentUser").mockReturnValue({
    data: {
      user_id: `u-${role}`,
      clerk_user_id: `clerk-${role}`,
      email: `${role}@acme-tech.example`,
      name: `Test ${role}`,
      tenant_id: "t-acme",
      clerk_org_id: "org_acme",
      tenant_name: "Acme Tech Solutions",
      role,
      is_hr_head: isHrHead,
      is_payroll_admin: false,
      permissions: [role],
      tenant_timezone: "Asia/Karachi",
      ui_locale: "en",
    },
    isLoading: false,
    isError: false,
    error: null,
  } as unknown as CurrentUserReturn);
}

describe("P2-43: Settings Security Tab (Maker-Checker Governance)", () => {
  const mutateAsync = vi.fn();

  beforeEach(() => {
    vi.clearAllMocks();
    mockUser("owner", true);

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

    vi.spyOn(connectorsHook, "useConnectors").mockReturnValue({
      data: [],
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    } as unknown as ConnectorsReturn);
    vi.spyOn(connectorsHook, "useToggleReadOnly").mockReturnValue({
      mutate: vi.fn(),
      isPending: false,
    } as unknown as ReturnType<typeof connectorsHook.useToggleReadOnly>);
    vi.spyOn(connectorsHook, "useRefreshConnector").mockReturnValue({
      mutate: vi.fn(),
      isPending: false,
    } as unknown as ReturnType<typeof connectorsHook.useRefreshConnector>);
    vi.spyOn(connectorsHook, "useRevokeConnector").mockReturnValue({
      mutate: vi.fn(),
      isPending: false,
    } as unknown as ReturnType<typeof connectorsHook.useRevokeConnector>);
    vi.spyOn(connectorsHook, "useReconnectConnector").mockReturnValue({
      mutate: vi.fn(),
      isPending: false,
    } as unknown as ReturnType<typeof connectorsHook.useReconnectConnector>);
    vi.spyOn(connectorsHook, "useGoogleAuthorize").mockReturnValue({
      mutate: vi.fn(),
      isPending: false,
    } as unknown as ReturnType<typeof connectorsHook.useGoogleAuthorize>);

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
        tenant_id: "t-acme",
        maker_checker_enforced: true,
        updated_by: "u-owner",
        updated_at: "2026-12-20T10:00:00Z",
      },
      isLoading: false,
      isFetching: false,
      error: null,
      refetch: vi.fn(),
    } as unknown as SecurityReturn);

    vi.spyOn(securityHook, "useUpdateTenantSecuritySettings").mockReturnValue({
      mutateAsync,
      isPending: false,
    } as unknown as UpdateSecurityReturn);
  });

  it("shows Security tab for Owner and HR Head, hides it for Manager and Employee", () => {
    const { rerender } = render(<SettingsPage />);
    expect(screen.getByRole("tab", { name: "Security" })).toBeInTheDocument();

    mockUser("employee", true);
    rerender(<SettingsPage />);
    expect(screen.getByRole("tab", { name: "Security" })).toBeInTheDocument();

    mockUser("manager", false);
    rerender(<SettingsPage />);
    expect(screen.queryByRole("tab", { name: "Security" })).not.toBeInTheDocument();

    mockUser("employee", false);
    rerender(<SettingsPage />);
    expect(screen.queryByRole("tab", { name: "Security" })).not.toBeInTheDocument();
  });

  it("requires Radix Dialog confirmation when Owner disables Maker-Checker and performs zero optimistic flip", async () => {
    let resolvePut: (val: securityHook.TenantSecuritySettingsResponse) => void = () => {};
    mutateAsync.mockReturnValue(
      new Promise<securityHook.TenantSecuritySettingsResponse>((resolve) => {
        resolvePut = resolve;
      })
    );

    render(<SecurityTab />);
    const toggle = screen.getByRole("switch", { name: /Toggle Maker-Checker Enforcement/i });
    expect(toggle).toHaveAttribute("aria-checked", "true");

    fireEvent.click(toggle);
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(screen.getByText(/Disable Maker-Checker Enforcement\?/i)).toBeInTheDocument();
    expect(mutateAsync).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Disable Maker-Checker" }));
    await waitFor(() => {
      expect(mutateAsync).toHaveBeenCalledTimes(1);
      expect(mutateAsync).toHaveBeenCalledWith({ maker_checker_enforced: false });
    });

    // Zero optimistic flip while PUT is pending
    expect(toggle).toHaveAttribute("aria-checked", "true");

    resolvePut({
      tenant_id: "t-acme",
      maker_checker_enforced: false,
      updated_by: "u-owner",
      updated_at: "2026-12-24T12:00:00Z",
    });

    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
  });

  it("renders read-only toggle for non-Owner HR Head and blocks unauthorized roles", () => {
    mockUser("employee", true);
    const { rerender } = render(<SecurityTab />);
    expect(screen.getByText(/Only an Organization Owner can modify/i)).toBeInTheDocument();
    expect(
      screen.getByRole("switch", { name: /Toggle Maker-Checker Enforcement/i })
    ).toBeDisabled();

    mockUser("manager", false);
    rerender(<SecurityTab />);
    expect(screen.getByText(/Restricted Governance Settings/i)).toBeInTheDocument();
  });

  it("renders offline StatePanel and describeApiError on HTTP failure", async () => {
    vi.spyOn(securityHook, "useTenantSecuritySettings").mockReturnValue({
      data: undefined,
      isLoading: false,
      isFetching: false,
      error: new ApiOfflineError("OFFLINE: unreachable"),
      refetch: vi.fn(),
    } as unknown as SecurityReturn);

    const { rerender } = render(<SecurityTab isOffline={true} />);
    expect(screen.getByText("Can't reach the server")).toBeInTheDocument();

    vi.spyOn(securityHook, "useTenantSecuritySettings").mockReturnValue({
      data: {
        tenant_id: "t-acme",
        maker_checker_enforced: true,
        updated_by: "u-owner",
        updated_at: "2026-12-20T10:00:00Z",
      },
      isLoading: false,
      isFetching: false,
      error: null,
      refetch: vi.fn(),
    } as unknown as SecurityReturn);
    mutateAsync.mockRejectedValueOnce(
      new ApiHttpError(403, "MAKER_CHECKER_VIOLATION", "Self-approval blocked")
    );

    rerender(<SecurityTab isOffline={false} />);
    fireEvent.click(screen.getByRole("switch", { name: /Toggle Maker-Checker Enforcement/i }));
    fireEvent.click(screen.getByRole("button", { name: "Disable Maker-Checker" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(/Self-Approval Blocked/i);
    expect(screen.getByRole("dialog")).toBeInTheDocument();
  });
});
