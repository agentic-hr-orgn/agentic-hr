import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import type { ChatMessage, ChatSession, TicketDetail } from "@agentic-hr/contracts";
import ApprovalsPage from "@/app/(dashboard)/approvals/page";
import PolicyChatPage from "@/app/(dashboard)/chat/page";
import { ChatHistorySidebar } from "@/components/chat/chat-history-sidebar";
import { TicketDetailDrawer } from "@/components/helpdesk/ticket-detail-drawer";
import { NotificationBell } from "@/components/layout/notification-bell";
import * as approvalsHook from "@/hooks/use-approvals";
import * as backendStatusHook from "@/hooks/use-backend-status";
import * as chatHook from "@/hooks/use-chat";
import * as currentUserHook from "@/hooks/use-current-user";
import * as notificationsHook from "@/hooks/use-notifications";
import * as ticketsHook from "@/hooks/use-tickets";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), refresh: vi.fn() }),
  usePathname: () => "/chat",
}));

vi.mock("@/hooks/use-approvals");
vi.mock("@/hooks/use-backend-status");
vi.mock("@/hooks/use-current-user");
vi.mock("@/hooks/use-chat");
vi.mock("@/hooks/use-tickets");
vi.mock("@/hooks/use-notifications");

type BackendStatusReturn = ReturnType<typeof backendStatusHook.useBackendStatus>;
type CurrentUserReturn = ReturnType<typeof currentUserHook.useCurrentUser>;
type ApprovalsReturn = ReturnType<typeof approvalsHook.useApprovals>;
type ApproveMutReturn = ReturnType<typeof approvalsHook.useApproveMutation>;
type RejectMutReturn = ReturnType<typeof approvalsHook.useRejectMutation>;
type ChangesMutReturn = ReturnType<typeof approvalsHook.useRequestChangesMutation>;
type ChatSessionsReturn = ReturnType<typeof chatHook.useChatSessions>;
type ChatMessagesReturn = ReturnType<typeof chatHook.useChatMessages>;
type CreateChatReturn = ReturnType<typeof chatHook.useCreateChatSession>;
type DeleteChatReturn = ReturnType<typeof chatHook.useDeleteChatSession>;
type FeedbackReturn = ReturnType<typeof chatHook.useSubmitAnswerFeedback>;
type AskHrReturn = ReturnType<typeof chatHook.useAskHrFromMessage>;
type StreamChatReturn = ReturnType<typeof chatHook.useStreamChat>;
type TicketDetailReturn = ReturnType<typeof ticketsHook.useTicketDetail>;
type UpdateTicketReturn = ReturnType<typeof ticketsHook.useUpdateTicket>;
type AddMsgReturn = ReturnType<typeof ticketsHook.useAddTicketMessage>;
type RateTicketReturn = ReturnType<typeof ticketsHook.useRateTicket>;
type ReopenTicketReturn = ReturnType<typeof ticketsHook.useReopenTicket>;
type NotificationsReturn = ReturnType<typeof notificationsHook.useNotifications>;
type MarkReadReturn = ReturnType<typeof notificationsHook.useMarkNotificationRead>;
type MarkAllReturn = ReturnType<typeof notificationsHook.useMarkAllNotificationsRead>;
type TriggerScanReturn = ReturnType<typeof notificationsHook.useTriggerExpiryScan>;

describe("P3-54 & P3-55 — Approvals Headings & Scrollable Region WCAG 2.1 AA", () => {
  beforeEach(() => {
    vi.clearAllMocks();

    vi.mocked(backendStatusHook.useBackendStatus).mockReturnValue({
      status: "live",
      health: null,
      isLive: true,
      isOffline: false,
      isChecking: false,
      useFakeIntegrations: true,
      refetch: vi.fn(),
      isFetching: false,
    } as unknown as BackendStatusReturn);

    vi.mocked(currentUserHook.useCurrentUser).mockReturnValue({
      data: {
        user_id: "u-owner",
        clerk_user_id: "clerk-owner",
        email: "owner@acme.example",
        name: "Acme Owner",
        tenant_id: "t-acme",
        clerk_org_id: "org_acme_tech_01",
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
      refetch: vi.fn(),
      isFetching: false,
    } as unknown as CurrentUserReturn);

    vi.mocked(approvalsHook.useApproveMutation).mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as ApproveMutReturn);
    vi.mocked(approvalsHook.useRejectMutation).mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as RejectMutReturn);
    vi.mocked(approvalsHook.useRequestChangesMutation).mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as ChangesMutReturn);
  });

  it("P3-54: renders non-empty headings and detail titles for policy.publish, leave.exception, attendance.post_lock_edit, and fallback", () => {
    const items = [
      {
        id: "appr-policy-001",
        tenant_id: "t-acme",
        requester_id: "u-hr",
        requester_name: "HR Lead",
        requester_email: "hr@acme.example",
        approval_type: "policy.publish",
        approver_role: "owner",
        status: "pending",
        current_revision: 1,
        payload: {
          document_id: "doc-1",
          title: "Leave Handbook 2027",
          version: 2,
          visibility: "all",
          doc_type: "company_policy",
          chunk_count: 14,
        },
        revisions: [],
        created_at: "2026-12-20T09:00:00Z",
        updated_at: "2026-12-20T09:00:00Z",
      },
      {
        id: "appr-leave-002",
        tenant_id: "t-acme",
        requester_id: "u-emp",
        requester_name: "Ali Staff",
        requester_email: "ali@acme.example",
        approval_type: "leave.exception",
        approver_role: "hr_head",
        status: "pending",
        current_revision: 1,
        payload: {
          leave_request_id: "lr-1",
          employee_id: "e-1",
          employee_name: "Ali Staff",
          leave_type_code: "annual",
          start_date: "2026-12-24",
          end_date: "2026-12-26",
          working_days: 3,
          justification: "Family wedding travel",
        },
        revisions: [],
        created_at: "2026-12-20T10:00:00Z",
        updated_at: "2026-12-20T10:00:00Z",
      },
      {
        id: "appr-att-003",
        tenant_id: "t-acme",
        requester_id: "u-mgr",
        requester_name: "Team Manager",
        requester_email: "mgr@acme.example",
        approval_type: "attendance.post_lock_edit",
        approver_role: "owner",
        status: "pending",
        current_revision: 1,
        payload: {
          employee_id: "e-2",
          employee_name: "Sara Khan",
          attendance_date: "2026-11-15",
          year_month: "2026-11",
          previous_status: "ABSENT",
          new_status: "PRESENT",
          reason: "Badge log delayed",
        },
        revisions: [],
        created_at: "2026-12-20T11:00:00Z",
        updated_at: "2026-12-20T11:00:00Z",
      },
      {
        id: "appr-custom-004",
        tenant_id: "t-acme",
        requester_id: "u-ops",
        requester_name: "Ops User",
        requester_email: "ops@acme.example",
        approval_type: "vendor.access_grant",
        approver_role: "owner",
        status: "pending",
        current_revision: 1,
        payload: {},
        revisions: [],
        created_at: "2026-12-20T12:00:00Z",
        updated_at: "2026-12-20T12:00:00Z",
      },
    ];

    vi.mocked(approvalsHook.useApprovals).mockReturnValue({
      data: items,
      isLoading: false,
      error: null,
      refetch: vi.fn(),
      isFetching: false,
    } as unknown as ApprovalsReturn);

    const { container } = render(<ApprovalsPage />);

    const cardHeadings = Array.from(container.querySelectorAll("h4")).map(
      (el) => el.textContent?.trim() ?? ""
    );
    expect(cardHeadings.every((text) => text.length > 0)).toBe(true);
    expect(screen.getByText("Publish: Leave Handbook 2027")).toBeInTheDocument();
    expect(screen.getByText("Leave Exception: Ali Staff")).toBeInTheDocument();
    expect(screen.getByText("Post-Lock Edit: Sara Khan")).toBeInTheDocument();
    expect(screen.getByText("Vendor Access Grant Approval")).toBeInTheDocument();

    // Detail CardTitle updates for each selected item
    expect(screen.getByText("Policy Publish Approval")).toBeInTheDocument();

    fireEvent.click(screen.getByText("Leave Exception: Ali Staff"));
    expect(screen.getByText("HR Leave Exception Approval")).toBeInTheDocument();

    fireEvent.click(screen.getByText("Post-Lock Edit: Sara Khan"));
    expect(screen.getByText("Post-Lock Attendance Edit Approval")).toBeInTheDocument();
  });

  it("P3-55: all 4 scrollable regions expose role='region', accessible labels, tabIndex=0, and focus-visible ring", () => {
    // 1. TicketDetailDrawer
    const ticketDetail: TicketDetail = {
      id: "tkt-10",
      tenant_id: "t-acme",
      ticket_number: "TKT-2026-0010",
      requester_user_id: "u-emp",
      assigned_to_user_id: "u-owner",
      category: "hr_policy",
      priority: "medium",
      status: "open",
      subject: "Scroll test ticket",
      description: "Testing accessible thread scrolling",
      source: "manual",
      source_session_id: null,
      sla_due_at: "2099-12-30T12:00:00Z",
      sla_reminder_at: "2099-12-30T08:00:00Z",
      sla_reminder_sent_at: null,
      sla_escalated_at: null,
      resolved_at: null,
      closed_at: null,
      reopen_until: null,
      satisfaction_rating: null,
      satisfaction_comment: null,
      created_at: "2026-12-20T09:00:00Z",
      updated_at: "2026-12-20T09:00:00Z",
      messages: [
        {
          id: "m-1",
          tenant_id: "t-acme",
          ticket_id: "tkt-10",
          author_user_id: "u-emp",
          body: "Initial ticket reply",
          is_internal: false,
          created_at: "2026-12-20T09:05:00Z",
        },
      ],
    };

    vi.mocked(ticketsHook.useTicketDetail).mockReturnValue({
      data: ticketDetail,
      isLoading: false,
      error: null,
      refetch: vi.fn(),
      isFetching: false,
    } as unknown as TicketDetailReturn);
    vi.mocked(ticketsHook.useUpdateTicket).mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as UpdateTicketReturn);
    vi.mocked(ticketsHook.useAddTicketMessage).mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as AddMsgReturn);
    vi.mocked(ticketsHook.useRateTicket).mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as RateTicketReturn);
    vi.mocked(ticketsHook.useReopenTicket).mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as ReopenTicketReturn);

    render(
      <TicketDetailDrawer
        ticketId="tkt-10"
        currentUserId="u-owner"
        canHandleTickets={true}
        staffOptions={[]}
        isOffline={false}
        onClose={vi.fn()}
      />
    );
    const threadRegion = screen.getByRole("region", { name: "Ticket conversation thread" });
    expect(threadRegion).toHaveAttribute("tabindex", "0");
    expect(threadRegion.className).toContain("focus-visible:ring-2");

    // 2. ChatHistorySidebar
    const sampleSession: ChatSession = {
      id: "s-1",
      tenant_id: "t-acme",
      user_id: "u-owner",
      title: "Leave Inquiry",
      language: "en",
      last_message_at: "2026-12-20T09:00:00Z",
      created_at: "2026-12-20T09:00:00Z",
      updated_at: "2026-12-20T09:00:00Z",
    };
    render(
      <ChatHistorySidebar
        sessions={[sampleSession]}
        activeSessionId="s-1"
        isLoading={false}
        isCreating={false}
        isDeletingId={null}
        isOffline={false}
        onSelectSession={vi.fn()}
        onCreateSession={vi.fn()}
        onDeleteSession={vi.fn()}
      />
    );
    const historyRegion = screen.getByRole("region", { name: "Chat session history" });
    expect(historyRegion).toHaveAttribute("tabindex", "0");
    expect(historyRegion.className).toContain("focus-visible:ring-2");

    // 3. PolicyChatPage messages region
    const sampleMsg: ChatMessage = {
      id: "cm-1",
      tenant_id: "t-acme",
      session_id: "s-1",
      role: "assistant",
      content: "Annual leave entitlement is 20 days.",
      language: "en",
      citations: [],
      tool_calls: [],
      abstained: false,
      created_at: "2026-12-20T09:01:00Z",
    };
    vi.mocked(chatHook.useChatSessions).mockReturnValue({
      data: [sampleSession],
      isLoading: false,
      error: null,
      refetch: vi.fn(),
      isFetching: false,
    } as unknown as ChatSessionsReturn);
    vi.mocked(chatHook.useChatMessages).mockReturnValue({
      data: [sampleMsg],
      isLoading: false,
      error: null,
      refetch: vi.fn(),
      isFetching: false,
    } as unknown as ChatMessagesReturn);
    vi.mocked(chatHook.useCreateChatSession).mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as CreateChatReturn);
    vi.mocked(chatHook.useDeleteChatSession).mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as DeleteChatReturn);
    vi.mocked(chatHook.useSubmitAnswerFeedback).mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as FeedbackReturn);
    vi.mocked(chatHook.useAskHrFromMessage).mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as AskHrReturn);
    vi.mocked(chatHook.useStreamChat).mockReturnValue({
      streamChat: vi.fn(),
      isStreaming: false,
      abort: vi.fn(),
    } as unknown as StreamChatReturn);

    render(<PolicyChatPage />);
    const chatRegion = screen.getByRole("region", { name: "Policy Brain conversation messages" });
    expect(chatRegion).toHaveAttribute("tabindex", "0");
    expect(chatRegion.className).toContain("focus-visible:ring-2");

    // 4. NotificationBell popover list
    vi.mocked(notificationsHook.useNotifications).mockReturnValue({
      data: { items: [], total: 0, unread_count: 0 },
      isLoading: false,
      error: null,
    } as unknown as NotificationsReturn);
    vi.mocked(notificationsHook.useMarkNotificationRead).mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as MarkReadReturn);
    vi.mocked(notificationsHook.useMarkAllNotificationsRead).mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as MarkAllReturn);
    vi.mocked(notificationsHook.useTriggerExpiryScan).mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as TriggerScanReturn);

    render(<NotificationBell />);
    fireEvent.click(screen.getByRole("button", { name: /Notifications/i }));
    const notifRegion = screen.getByRole("region", { name: "Notifications list" });
    expect(notifRegion).toHaveAttribute("tabindex", "0");
    expect(notifRegion.className).toContain("focus-visible:ring-2");
  });
});
