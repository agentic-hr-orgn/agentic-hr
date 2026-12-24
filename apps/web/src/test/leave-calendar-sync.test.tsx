import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { LeaveRequestResponse } from "@agentic-hr/contracts";
import { HrOverviewTab } from "@/components/leave/hr-overview-tab";
import {
  CalendarSyncBadge,
  RetryCalendarSyncDialogButton,
} from "@/components/leave/leave-status-badges";
import { MyRequestsTab } from "@/components/leave/my-requests-tab";
import * as currentUserHook from "@/hooks/use-current-user";
import * as leaveHook from "@/hooks/use-leave";
import { ApiHttpError, ApiOfflineError } from "@/lib/api-request";

vi.mock("@/hooks/use-current-user");
vi.mock("@/hooks/use-leave");

type CurrentUserReturn = ReturnType<typeof currentUserHook.useCurrentUser>;
type RetryReturn = ReturnType<typeof leaveHook.useRetryLeaveCalendarSync>;
type CancelReturn = ReturnType<typeof leaveHook.useCancelLeaveRequest>;
type OverviewReturn = ReturnType<typeof leaveHook.useLeaveOverview>;

const BASE_REQUEST: LeaveRequestResponse = {
  id: "lr-1",
  tenant_id: "t-acme",
  employee_id: "emp-1",
  employee_name: "Ali Raza",
  department_name: "Engineering",
  leave_type_id: "lt-annual",
  leave_type_code: "annual",
  leave_type_name: "Annual Leave",
  start_date: "2026-12-10",
  end_date: "2026-12-11",
  is_half_day: false,
  half_day_period: null,
  working_days: "2.00",
  reason: "Family event",
  document_id: null,
  policy_check_status: "OK",
  policy_check_reasons: [],
  status: "approved",
  approver_user_id: "u-mgr",
  escalated_to_user_id: null,
  hr_exception_approval_id: null,
  hr_exception_status: null,
  workflow_id: "wf-1",
  calendar_event_id: null,
  calendar_event_ids: [],
  calendar_sync: "failed",
  sheets_row_synced: true,
  decided_by: "u-mgr",
  decided_at: "2026-12-01T10:00:00Z",
  decision_note: "Approved",
  created_at: "2026-12-01T09:00:00Z",
  updated_at: "2026-12-01T10:00:00Z",
};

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

describe("P2-43: Leave calendar_sync badges & Owner/HR Head retry dialog", () => {
  const retryMutateAsync = vi.fn();

  beforeEach(() => {
    vi.clearAllMocks();
    mockUser("owner", true);
    vi.spyOn(leaveHook, "useRetryLeaveCalendarSync").mockReturnValue({
      mutateAsync: retryMutateAsync,
      isPending: false,
    } as unknown as RetryReturn);
    vi.spyOn(leaveHook, "useCancelLeaveRequest").mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as CancelReturn);
    vi.spyOn(leaveHook, "useLeaveOverview").mockReturnValue({
      data: {
        total_requests: 1,
        pending_count: 0,
        pending_hr_exception_count: 0,
        approved_count: 1,
        rejected_count: 0,
        cancelled_count: 0,
        requests: [BASE_REQUEST],
      },
      isLoading: false,
      error: null,
    } as unknown as OverviewReturn);
  });

  it("renders accessible text badges for all 4 calendar_sync statuses", () => {
    const { rerender } = render(<CalendarSyncBadge status="synced" />);
    expect(screen.getByText("Calendar Synced")).toBeInTheDocument();

    rerender(<CalendarSyncBadge status="pending" />);
    expect(screen.getByText("Calendar Sync Pending")).toBeInTheDocument();

    rerender(<CalendarSyncBadge status="failed" />);
    expect(screen.getByText("Calendar Sync Failed")).toBeInTheDocument();

    rerender(<CalendarSyncBadge status="not_applicable" />);
    expect(screen.getByText("Calendar N/A")).toBeInTheDocument();
  });

  it("shows Retry calendar sync button strictly for Owner / HR Head on failed status only", () => {
    const { rerender } = render(
      <RetryCalendarSyncDialogButton request={BASE_REQUEST} isOffline={false} />
    );
    expect(screen.getByRole("button", { name: /Retry calendar sync/i })).toBeInTheDocument();

    // HR Head sees button
    mockUser("employee", true);
    rerender(<RetryCalendarSyncDialogButton request={BASE_REQUEST} isOffline={false} />);
    expect(screen.getByRole("button", { name: /Retry calendar sync/i })).toBeInTheDocument();

    // Non-failed status hides button even for Owner
    mockUser("owner", true);
    rerender(
      <RetryCalendarSyncDialogButton
        request={{ ...BASE_REQUEST, calendar_sync: "synced" }}
        isOffline={false}
      />
    );
    expect(screen.queryByRole("button", { name: /Retry calendar sync/i })).not.toBeInTheDocument();

    // Manager & Employee cannot retry
    mockUser("manager", false);
    rerender(<RetryCalendarSyncDialogButton request={BASE_REQUEST} isOffline={false} />);
    expect(screen.queryByRole("button", { name: /Retry calendar sync/i })).not.toBeInTheDocument();

    mockUser("employee", false);
    rerender(<RetryCalendarSyncDialogButton request={BASE_REQUEST} isOffline={false} />);
    expect(screen.queryByRole("button", { name: /Retry calendar sync/i })).not.toBeInTheDocument();
  });

  it("opens Radix confirmation dialog, calls retry endpoint once, and surfaces 403/offline errors", async () => {
    retryMutateAsync.mockResolvedValueOnce({ ...BASE_REQUEST, calendar_sync: "pending" });

    render(<HrOverviewTab canManage={true} isOffline={false} />);
    expect(screen.getByText("Calendar Sync Failed")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /Retry calendar sync/i }));
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(retryMutateAsync).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Confirm Retry" }));
    await waitFor(() => {
      expect(retryMutateAsync).toHaveBeenCalledTimes(1);
      expect(retryMutateAsync).toHaveBeenCalledWith("lr-1");
    });
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });

    // 403 error keeps dialog open and renders descriptive alert
    retryMutateAsync.mockRejectedValueOnce(new ApiHttpError(403, "FORBIDDEN", "HR Head required"));
    fireEvent.click(screen.getByRole("button", { name: /Retry calendar sync/i }));
    fireEvent.click(screen.getByRole("button", { name: "Confirm Retry" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(/HR Head required/i);

    // Offline error shows offline guidance
    retryMutateAsync.mockRejectedValueOnce(new ApiOfflineError("OFFLINE: backend down"));
    fireEvent.click(screen.getByRole("button", { name: "Confirm Retry" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(/Can't Reach the Server/i);
  });

  it("shows CalendarSyncBadge in MyRequestsTab without retry button for plain employees", () => {
    mockUser("employee", false);
    render(<MyRequestsTab requests={[BASE_REQUEST]} isLoading={false} isOffline={false} />);
    expect(screen.getByText("Calendar Sync Failed")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Retry calendar sync/i })).not.toBeInTheDocument();
  });
});
