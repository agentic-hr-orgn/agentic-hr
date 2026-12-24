import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import type { EmployeeProfile, TicketDetail } from "@agentic-hr/contracts";
import PoliciesPage from "@/app/(dashboard)/policies/page";
import PolicyPreviewPage from "@/app/(dashboard)/policies/[id]/preview/page";
import { EmployeeProfileDrawer } from "@/components/employees/employee-profile-drawer";
import { TicketDetailDrawer } from "@/components/helpdesk/ticket-detail-drawer";
import { Header } from "@/components/layout/header";
import * as backendStatusHook from "@/hooks/use-backend-status";
import * as currentUserHook from "@/hooks/use-current-user";
import * as employeesHook from "@/hooks/use-employees";
import * as notificationsHook from "@/hooks/use-notifications";
import * as policiesHook from "@/hooks/use-policies";
import * as ticketsHook from "@/hooks/use-tickets";
import { ApiHttpError, ApiOfflineError } from "@/lib/api-request";

vi.mock("next/navigation", () => ({
  usePathname: () => "/settings",
  useParams: () => ({ id: "pol-1" }),
  useSearchParams: () => new URLSearchParams(),
}));
vi.mock("@clerk/nextjs", () => ({
  useAuth: () => ({
    isLoaded: true,
    isSignedIn: true,
    userId: "u-owner",
    orgId: "org_acme",
    getToken: vi.fn().mockResolvedValue("tok"),
  }),
  OrganizationSwitcher: () => <div data-testid="org-switcher" />,
  UserButton: () => <div data-testid="user-btn" />,
}));
vi.mock("@/hooks/use-backend-status");
vi.mock("@/hooks/use-current-user");
vi.mock("@/hooks/use-employees");
vi.mock("@/hooks/use-notifications");
vi.mock("@/hooks/use-policies");
vi.mock("@/hooks/use-tickets");

const OWNER = {
  user_id: "u-owner",
  clerk_user_id: "clerk-owner",
  email: "owner@acme-tech.example",
  name: "Acme Owner",
  tenant_id: "t-acme",
  clerk_org_id: "org_acme",
  tenant_name: "Acme Tech Solutions",
  role: "owner",
  is_hr_head: true,
  is_payroll_admin: true,
  permissions: ["owner"],
  tenant_timezone: "Asia/Karachi",
  ui_locale: "en",
};

const PROFILE: EmployeeProfile = {
  id: "emp-1",
  tenant_id: "t-acme",
  user_id: "u-owner",
  employee_code: "EMP-1",
  full_name: "Acme Owner",
  email: "owner@acme-tech.example",
  phone: "0300-0000000",
  department_id: "dept-1",
  department_name: "Leadership",
  manager_id: null,
  manager_name: null,
  manager_email: null,
  job_title: "CEO",
  employment_type: "full_time",
  join_date: "2024-01-01",
  status: "active",
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-12-20T05:00:00Z",
  can_view_sensitive: true,
  can_edit_sensitive: true,
  cnic: "42101-1111111-1",
  bank_account: "PK00ACME1234",
  cnic_masked: "*****-*******-1",
  bank_account_masked: "****1234",
};

const TICKET: TicketDetail = {
  id: "tk-1",
  tenant_id: "t-acme",
  ticket_number: "HR-1001",
  requester_user_id: "u-owner",
  category: "hr_policy",
  priority: "medium",
  status: "open",
  subject: "Leave policy inquiry",
  description: "Need details about annual leave carry-forward.",
  source: "manual",
  assigned_to_user_id: null,
  sla_reminder_at: "2026-12-25T06:00:00Z",
  sla_due_at: "2026-12-25T10:00:00Z",
  reopen_until: null,
  satisfaction_rating: null,
  satisfaction_comment: null,
  created_at: "2026-12-24T09:00:00Z",
  updated_at: "2026-12-24T09:00:00Z",
  messages: [],
};

describe("8-File Unread Sweep Regressions (P3-33 through P3-40) & 1280px Header polish", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.spyOn(currentUserHook, "useCurrentUser").mockReturnValue({
      data: OWNER,
      isLoading: false,
      isError: false,
      error: null,
    } as unknown as ReturnType<typeof currentUserHook.useCurrentUser>);
    vi.spyOn(backendStatusHook, "useBackendStatus").mockReturnValue({
      status: "live",
      health: null,
      isLive: true,
      isOffline: false,
      isChecking: false,
      useFakeIntegrations: true,
      refetch: vi.fn(),
      isFetching: false,
    } as unknown as ReturnType<typeof backendStatusHook.useBackendStatus>);
    vi.spyOn(notificationsHook, "useNotifications").mockReturnValue({
      data: { items: [], total: 0, unread_count: 0 },
      isLoading: false,
      error: null,
    } as unknown as ReturnType<typeof notificationsHook.useNotifications>);
    vi.spyOn(notificationsHook, "useMarkNotificationRead").mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as ReturnType<typeof notificationsHook.useMarkNotificationRead>);
    vi.spyOn(notificationsHook, "useMarkAllNotificationsRead").mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as ReturnType<typeof notificationsHook.useMarkAllNotificationsRead>);
    vi.spyOn(notificationsHook, "useTriggerExpiryScan").mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as ReturnType<typeof notificationsHook.useTriggerExpiryScan>);
    vi.spyOn(employeesHook, "useEmployeeProfile").mockReturnValue({
      data: PROFILE,
      isLoading: false,
      isFetching: false,
      error: null,
      refetch: vi.fn(),
    } as unknown as ReturnType<typeof employeesHook.useEmployeeProfile>);
    vi.spyOn(employeesHook, "useEmployeeDocuments").mockReturnValue({
      data: [],
      isLoading: false,
      isFetching: false,
      error: null,
      refetch: vi.fn(),
    } as unknown as ReturnType<typeof employeesHook.useEmployeeDocuments>);
    vi.spyOn(employeesHook, "useUpdateEmployee").mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as ReturnType<typeof employeesHook.useUpdateEmployee>);
    vi.spyOn(employeesHook, "useUploadEmployeeDocument").mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as ReturnType<typeof employeesHook.useUploadEmployeeDocument>);
    vi.spyOn(employeesHook, "useDownloadEmployeeDocument").mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as ReturnType<typeof employeesHook.useDownloadEmployeeDocument>);
    vi.spyOn(employeesHook, "useDeleteEmployeeDocument").mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as ReturnType<typeof employeesHook.useDeleteEmployeeDocument>);
    vi.spyOn(policiesHook, "usePolicies").mockReturnValue({
      data: [],
      isLoading: false,
      error: null,
      refetch: vi.fn(),
      isFetching: false,
    } as unknown as ReturnType<typeof policiesHook.usePolicies>);
    vi.spyOn(policiesHook, "usePolicyReviewQueue").mockReturnValue({
      data: [],
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    } as unknown as ReturnType<typeof policiesHook.usePolicyReviewQueue>);
    vi.spyOn(policiesHook, "useUploadPolicy").mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as ReturnType<typeof policiesHook.useUploadPolicy>);
    vi.spyOn(policiesHook, "usePublishPolicy").mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as ReturnType<typeof policiesHook.usePublishPolicy>);
    vi.spyOn(policiesHook, "useReingestPolicy").mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as ReturnType<typeof policiesHook.useReingestPolicy>);
    vi.spyOn(policiesHook, "useDeletePolicy").mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as ReturnType<typeof policiesHook.useDeletePolicy>);
    vi.spyOn(policiesHook, "useFixPolicyPage").mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as ReturnType<typeof policiesHook.useFixPolicyPage>);
    vi.spyOn(policiesHook, "useFixPolicyChunk").mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as ReturnType<typeof policiesHook.useFixPolicyChunk>);
    vi.spyOn(policiesHook, "usePolicyPreview").mockReturnValue({
      data: undefined,
      isLoading: false,
      error: new ApiOfflineError("OFFLINE: backend down"),
      refetch: vi.fn(),
      isFetching: false,
    } as unknown as ReturnType<typeof policiesHook.usePolicyPreview>);
    vi.spyOn(ticketsHook, "useUpdateTicket").mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as ReturnType<typeof ticketsHook.useUpdateTicket>);
    vi.spyOn(ticketsHook, "useAddTicketMessage").mockReturnValue({
      mutateAsync: vi.fn().mockRejectedValue(new ApiOfflineError("OFFLINE: disconnected")),
      isPending: false,
    } as unknown as ReturnType<typeof ticketsHook.useAddTicketMessage>);
    vi.spyOn(ticketsHook, "useRateTicket").mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as ReturnType<typeof ticketsHook.useRateTicket>);
    vi.spyOn(ticketsHook, "useReopenTicket").mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as ReturnType<typeof ticketsHook.useReopenTicket>);
  });

  it("P3-33 & P3-34: replaces Last Updated (PKT) with Last Updated and adds keyboard tablist + labeled Reveal button", () => {
    render(
      <EmployeeProfileDrawer
        employeeId="emp-1"
        onClose={vi.fn()}
        departments={[]}
        managerOptions={[]}
      />
    );
    expect(screen.getByText("Last Updated")).toBeInTheDocument();
    expect(screen.queryByText("Last Updated (PKT)")).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /Reveal sensitive CNIC and bank account details/i })
    ).toBeInTheDocument();

    const profileTab = screen.getByRole("tab", { name: /Profile & PII/i });
    const docsTab = screen.getByRole("tab", { name: /Document Vault/i });
    fireEvent.keyDown(profileTab, { key: "ArrowRight" });
    expect(docsTab).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("tabpanel")).toBeInTheDocument();
  });

  it("P3-35: renders offline StatePanel instead of empty drawer body when profile query is offline", () => {
    vi.spyOn(employeesHook, "useEmployeeProfile").mockReturnValue({
      data: undefined,
      isLoading: false,
      isFetching: false,
      error: new ApiOfflineError("OFFLINE: unreachable"),
      refetch: vi.fn(),
    } as unknown as ReturnType<typeof employeesHook.useEmployeeProfile>);

    render(
      <EmployeeProfileDrawer
        employeeId="emp-1"
        onClose={vi.fn()}
        departments={[]}
        managerOptions={[]}
      />
    );
    expect(screen.getByText(/Can't load employee profile/i)).toBeInTheDocument();
  });

  it("P3-36 & P3-37: replaces stale Stage 7 copy with live /chat link and maps PARSE_LIMIT_EXCEEDED error", () => {
    vi.spyOn(policiesHook, "usePolicies").mockReturnValue({
      data: [
        {
          id: "pol-err",
          tenant_id: "t-acme",
          title: "Huge Handbook",
          doc_type: "company_policy",
          visibility: "all",
          language: "en",
          version: 1,
          lifecycle_status: "draft",
          ingestion_status: "failed",
          file_name: "huge.pdf",
          mime_type: "application/pdf",
          size_bytes: 1024,
          page_count: 0,
          source: "upload",
          error_message: "PARSE_LIMIT_EXCEEDED: max_pages",
          low_confidence_pages: [],
          has_prompt_injection_warning: false,
          created_at: "2026-12-01T00:00:00Z",
          updated_at: "2026-12-01T00:00:00Z",
        },
      ],
      isLoading: false,
      error: null,
      refetch: vi.fn(),
      isFetching: false,
    } as unknown as ReturnType<typeof policiesHook.usePolicies>);

    render(<PoliciesPage />);
    expect(screen.queryByText(/arrives in Stage 7/i)).not.toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: /Grounded Cited Q&A active in Policy Brain Chat/i })
    ).toHaveAttribute("href", "/chat");
    expect(screen.getByText(/exceeded safe extraction limits/i)).toBeInTheDocument();
  });

  it("P3-38: PolicyPreviewPage renders offline StatePanel with Retry instead of unavailable copy", () => {
    render(<PolicyPreviewPage />);
    expect(screen.getByText(/Can't load policy preview/i)).toBeInTheDocument();
    expect(screen.getAllByRole("button", { name: "Retry" }).length).toBeGreaterThanOrEqual(1);
  });

  it("P3-39: TicketDetailDrawer renders offline StatePanel instead of Ticket not found and surfaces offline reply error", async () => {
    vi.spyOn(ticketsHook, "useTicketDetail").mockReturnValue({
      data: undefined,
      isLoading: false,
      isFetching: false,
      error: new ApiOfflineError("OFFLINE: ticket service down"),
      refetch: vi.fn(),
    } as unknown as ReturnType<typeof ticketsHook.useTicketDetail>);

    const { rerender } = render(
      <TicketDetailDrawer
        ticketId="tk-1"
        canHandleTickets={true}
        staffOptions={[]}
        isOffline={false}
      />
    );
    expect(screen.queryByText("Ticket not found.")).not.toBeInTheDocument();
    expect(screen.getByText(/Can't load ticket details/i)).toBeInTheDocument();

    // Mutation offline error is surfaced (not swallowed)
    vi.spyOn(ticketsHook, "useTicketDetail").mockReturnValue({
      data: TICKET,
      isLoading: false,
      isFetching: false,
      error: null,
      refetch: vi.fn(),
    } as unknown as ReturnType<typeof ticketsHook.useTicketDetail>);

    rerender(
      <TicketDetailDrawer
        ticketId="tk-1"
        canHandleTickets={true}
        staffOptions={[]}
        isOffline={false}
      />
    );
    fireEvent.change(screen.getByPlaceholderText(/Write a reply/i), {
      target: { value: "Checking on this." },
    });
    fireEvent.click(screen.getByRole("button", { name: /Send Reply/i }));
    expect(await screen.findByRole("alert")).toHaveTextContent(/disconnected/i);

    // HTTP error displays formatted error
    vi.spyOn(ticketsHook, "useTicketDetail").mockReturnValue({
      data: undefined,
      isLoading: false,
      isFetching: false,
      error: new ApiHttpError(403, "FORBIDDEN", "Access denied"),
      refetch: vi.fn(),
    } as unknown as ReturnType<typeof ticketsHook.useTicketDetail>);
    rerender(
      <TicketDetailDrawer
        ticketId="tk-1"
        canHandleTickets={false}
        staffOptions={[]}
        isOffline={false}
      />
    );
    expect(screen.getByRole("alert")).toHaveTextContent(/Access denied/i);
  });

  it("Header renders full Platform Settings title on /settings route", () => {
    render(<Header />);
    expect(screen.getByRole("heading", { name: "Platform Settings" })).toBeInTheDocument();
  });
});
