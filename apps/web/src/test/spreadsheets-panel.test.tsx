import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ConnectorResponse } from "@agentic-hr/contracts";
import { SpreadsheetsPanel } from "@/components/settings/spreadsheets-panel";
import * as currentUserHook from "@/hooks/use-current-user";
import * as sheetsHook from "@/hooks/use-sheets-registry";
import { ApiHttpError } from "@/lib/api-request";

vi.mock("@/hooks/use-current-user");
vi.mock("@/hooks/use-sheets-registry");

type CurrentUserReturn = ReturnType<typeof currentUserHook.useCurrentUser>;
type SheetsReturn = ReturnType<typeof sheetsHook.useTenantSpreadsheets>;
type ProvisionReturn = ReturnType<typeof sheetsHook.useProvisionSpreadsheets>;

const CONNECTED: ConnectorResponse = {
  id: "conn-1",
  tenant_id: "t-acme",
  provider: "google",
  account_email: "owner@acme-tech.example",
  scopes: ["https://www.googleapis.com/auth/drive.file"],
  status: "connected",
  is_read_only: false,
  jobs_paused: false,
  error_message: null,
  created_at: "2026-12-01T10:00:00Z",
  updated_at: "2026-12-01T10:00:00Z",
};

const SAMPLE_ROWS: sheetsHook.TenantSpreadsheetResponse[] = [
  {
    id: "ss-1",
    tenant_id: "t-acme",
    credential_id: "conn-1",
    purpose: "employee_directory",
    spreadsheet_id: "1AbCdEfRealSheetId",
    sheet_name: "Employees",
    title: "Acme HR Synced View",
    status: "active",
    last_synced_at: "2026-12-20T05:00:00Z",
    last_reconciled_at: "2026-12-20T06:00:00Z",
    created_by: "u-owner",
    created_at: "2026-12-01T10:00:00Z",
    updated_at: "2026-12-20T06:00:00Z",
  },
];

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

describe("P2-43: SpreadsheetsPanel (Registry & Provisioning)", () => {
  const provisionMutateAsync = vi.fn();

  beforeEach(() => {
    vi.clearAllMocks();
    mockUser("owner", true);
    vi.spyOn(sheetsHook, "useTenantSpreadsheets").mockReturnValue({
      data: SAMPLE_ROWS,
      isLoading: false,
      isFetching: false,
      error: null,
      refetch: vi.fn(),
    } as unknown as SheetsReturn);
    vi.spyOn(sheetsHook, "useProvisionSpreadsheets").mockReturnValue({
      mutateAsync: provisionMutateAsync,
      isPending: false,
    } as unknown as ProvisionReturn);
  });

  it("renders registry rows with external link only in live mode for real spreadsheet IDs", () => {
    const { rerender } = render(
      <SpreadsheetsPanel
        activeConnector={CONNECTED}
        isOffline={false}
        useFakeIntegrations={false}
      />
    );
    expect(screen.getByText("Employee Directory")).toBeInTheDocument();
    expect(screen.getByText("Employees")).toBeInTheDocument();
    const link = screen.getByRole("link", { name: /Acme HR Synced View/i });
    expect(link).toHaveAttribute(
      "href",
      "https://docs.google.com/spreadsheets/d/1AbCdEfRealSheetId"
    );

    // Fake mode hides external link
    rerender(
      <SpreadsheetsPanel activeConnector={CONNECTED} isOffline={false} useFakeIntegrations={true} />
    );
    expect(screen.queryByRole("link", { name: /Acme HR Synced View/i })).not.toBeInTheDocument();
    expect(screen.getByText("Acme HR Synced View")).toBeInTheDocument();

    // fake_* ID hides external link even when useFakeIntegrations=false
    vi.spyOn(sheetsHook, "useTenantSpreadsheets").mockReturnValue({
      data: [{ ...SAMPLE_ROWS[0], spreadsheet_id: "fake_sheet_123" }],
      isLoading: false,
      isFetching: false,
      error: null,
      refetch: vi.fn(),
    } as unknown as SheetsReturn);
    rerender(
      <SpreadsheetsPanel
        activeConnector={CONNECTED}
        isOffline={false}
        useFakeIntegrations={false}
      />
    );
    expect(screen.queryByRole("link", { name: /Acme HR Synced View/i })).not.toBeInTheDocument();
  });

  it("restricts Provision spreadsheets CTA to Owner and HR Head only", () => {
    const { rerender } = render(
      <SpreadsheetsPanel activeConnector={CONNECTED} isOffline={false} useFakeIntegrations={true} />
    );
    expect(screen.getByRole("button", { name: /Provision spreadsheets/i })).toBeInTheDocument();

    mockUser("employee", true);
    rerender(
      <SpreadsheetsPanel activeConnector={CONNECTED} isOffline={false} useFakeIntegrations={true} />
    );
    expect(screen.getByRole("button", { name: /Provision spreadsheets/i })).toBeInTheDocument();

    mockUser("manager", false);
    rerender(
      <SpreadsheetsPanel activeConnector={CONNECTED} isOffline={false} useFakeIntegrations={true} />
    );
    expect(
      screen.queryByRole("button", { name: /Provision spreadsheets/i })
    ).not.toBeInTheDocument();

    mockUser("employee", false);
    rerender(
      <SpreadsheetsPanel activeConnector={CONNECTED} isOffline={false} useFakeIntegrations={true} />
    );
    expect(
      screen.queryByRole("button", { name: /Provision spreadsheets/i })
    ).not.toBeInTheDocument();
    expect(screen.getByText(/requires a verified Owner, Manager, or HR Head/i)).toBeInTheDocument();
  });

  it("disables provisioning with clear explanation for offline, missing credential, read-only, paused, and revoked states", () => {
    const { rerender } = render(
      <SpreadsheetsPanel activeConnector={null} isOffline={false} useFakeIntegrations={true} />
    );
    expect(screen.getByRole("button", { name: /Provision spreadsheets/i })).toBeDisabled();
    expect(screen.getByText(/Connect a Google Workspace account/i)).toBeInTheDocument();

    rerender(
      <SpreadsheetsPanel
        activeConnector={{ ...CONNECTED, is_read_only: true }}
        isOffline={false}
        useFakeIntegrations={true}
      />
    );
    expect(screen.getByRole("button", { name: /Provision spreadsheets/i })).toBeDisabled();
    expect(screen.getByText(/Read-Only Mode is active/i)).toBeInTheDocument();

    rerender(
      <SpreadsheetsPanel
        activeConnector={{ ...CONNECTED, jobs_paused: true }}
        isOffline={false}
        useFakeIntegrations={true}
      />
    );
    expect(screen.getByRole("button", { name: /Provision spreadsheets/i })).toBeDisabled();
    expect(screen.getByText(/background jobs are paused/i)).toBeInTheDocument();

    rerender(
      <SpreadsheetsPanel
        activeConnector={{ ...CONNECTED, status: "revoked" }}
        isOffline={false}
        useFakeIntegrations={true}
      />
    );
    expect(screen.getByRole("button", { name: /Provision spreadsheets/i })).toBeDisabled();
    expect(screen.getByText(/connector is revoked/i)).toBeInTheDocument();

    rerender(
      <SpreadsheetsPanel activeConnector={CONNECTED} isOffline={true} useFakeIntegrations={true} />
    );
    expect(screen.getByRole("button", { name: /Provision spreadsheets/i })).toBeDisabled();
    expect(
      screen.getByText(/cannot provision Google Spreadsheets while the backend is unreachable/i)
    ).toBeInTheDocument();
  });

  it("shows NO_SPREADSHEET_REGISTERED empty state, guards double-click, and maps errors via describeApiError", async () => {
    vi.spyOn(sheetsHook, "useTenantSpreadsheets").mockReturnValue({
      data: [],
      isLoading: false,
      isFetching: false,
      error: null,
      refetch: vi.fn(),
    } as unknown as SheetsReturn);

    provisionMutateAsync.mockResolvedValueOnce({
      spreadsheet_id: "fake_new_1",
      title: "Acme Workspace",
      spreadsheets: SAMPLE_ROWS,
    });

    const { rerender } = render(
      <SpreadsheetsPanel activeConnector={CONNECTED} isOffline={false} useFakeIntegrations={true} />
    );
    expect(screen.getByText(/NO_SPREADSHEET_REGISTERED/i)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /Provision spreadsheets/i }));
    await waitFor(() => {
      expect(provisionMutateAsync).toHaveBeenCalledTimes(1);
    });
    expect(await screen.findByText(/Provisioned 1 synced view tab/i)).toBeInTheDocument();

    vi.spyOn(sheetsHook, "useProvisionSpreadsheets").mockReturnValue({
      mutateAsync: provisionMutateAsync,
      isPending: true,
    } as unknown as ProvisionReturn);
    rerender(
      <SpreadsheetsPanel activeConnector={CONNECTED} isOffline={false} useFakeIntegrations={true} />
    );
    expect(screen.getByRole("button", { name: /Provisioning/i })).toBeDisabled();

    vi.spyOn(sheetsHook, "useProvisionSpreadsheets").mockReturnValue({
      mutateAsync: vi
        .fn()
        .mockRejectedValueOnce(new ApiHttpError(403, "CONNECTOR_READ_ONLY", "Read only")),
      isPending: false,
    } as unknown as ProvisionReturn);
    rerender(
      <SpreadsheetsPanel activeConnector={CONNECTED} isOffline={false} useFakeIntegrations={true} />
    );
    fireEvent.click(screen.getByRole("button", { name: /Provision spreadsheets/i }));
    expect(await screen.findByRole("alert")).toHaveTextContent(/Google Connector Is Read-Only/i);
  });
});
