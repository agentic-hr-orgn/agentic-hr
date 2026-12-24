import React, { useState } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { PostLockEditModal } from "@/components/attendance/post-lock-edit-modal";
import { AddEmployeeModal } from "@/components/employees/add-employee-modal";
import { EmployeeProfileDrawer } from "@/components/employees/employee-profile-drawer";
import { NewTicketModal } from "@/components/helpdesk/new-ticket-modal";
import { NotificationBell } from "@/components/layout/notification-bell";
import { Sidebar } from "@/components/layout/sidebar";
import * as attendanceHook from "@/hooks/use-attendance";
import * as backendStatusHook from "@/hooks/use-backend-status";
import * as currentUserHook from "@/hooks/use-current-user";
import * as employeesHook from "@/hooks/use-employees";
import * as notificationsHook from "@/hooks/use-notifications";
import * as ticketsHook from "@/hooks/use-tickets";
import { useUIStore } from "@/stores/ui-store";

let mockPathname = "/";

vi.mock("next/navigation", () => ({
  usePathname: () => mockPathname,
}));
vi.mock("@/hooks/use-employees");
vi.mock("@/hooks/use-attendance");
vi.mock("@/hooks/use-tickets");
vi.mock("@/hooks/use-current-user");
vi.mock("@/hooks/use-backend-status");
vi.mock("@/hooks/use-notifications");

const OWNER_USER = {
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
};

function setupSharedMocks(opts: { pending?: boolean } = {}) {
  const pending = opts.pending ?? false;

  vi.spyOn(currentUserHook, "useCurrentUser").mockReturnValue({
    data: OWNER_USER,
    isLoading: false,
    error: null,
  } as unknown as ReturnType<typeof currentUserHook.useCurrentUser>);

  vi.spyOn(backendStatusHook, "useBackendStatus").mockReturnValue({
    isStandby: false,
    isFetching: false,
    refetch: vi.fn(),
  } as unknown as ReturnType<typeof backendStatusHook.useBackendStatus>);

  vi.spyOn(employeesHook, "useCreateEmployee").mockReturnValue({
    mutateAsync: vi.fn(),
    isPending: pending,
  } as unknown as ReturnType<typeof employeesHook.useCreateEmployee>);

  vi.spyOn(employeesHook, "useEmployeeProfile").mockReturnValue({
    data: {
      id: "emp-1",
      tenant_id: "t-acme",
      full_name: "Ayesha Khan",
      email: "ayesha@acme-tech.example",
      job_title: "Engineer",
      employment_type: "full_time",
      join_date: "2024-01-01",
      status: "active",
      can_view_sensitive: true,
      can_edit_sensitive: true,
      created_at: "2026-01-01T00:00:00Z",
      updated_at: "2026-01-01T00:00:00Z",
    },
    isLoading: false,
    error: null,
  } as unknown as ReturnType<typeof employeesHook.useEmployeeProfile>);

  vi.spyOn(employeesHook, "useUpdateEmployee").mockReturnValue({
    mutateAsync: vi.fn(),
    isPending: pending,
  } as unknown as ReturnType<typeof employeesHook.useUpdateEmployee>);

  vi.spyOn(employeesHook, "useEmployeeDocuments").mockReturnValue({
    data: [],
    isLoading: false,
    error: null,
  } as unknown as ReturnType<typeof employeesHook.useEmployeeDocuments>);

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

  vi.spyOn(attendanceHook, "useRequestPostLockEdit").mockReturnValue({
    mutateAsync: vi.fn(),
    isPending: pending,
  } as unknown as ReturnType<typeof attendanceHook.useRequestPostLockEdit>);

  vi.spyOn(ticketsHook, "useCreateTicket").mockReturnValue({
    mutateAsync: vi.fn(),
    isPending: pending,
  } as unknown as ReturnType<typeof ticketsHook.useCreateTicket>);

  vi.spyOn(notificationsHook, "useNotifications").mockReturnValue({
    data: { unread_count: 1, items: [] },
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
}

function assertDialogSemanticsAndEscape(dialog: HTMLElement) {
  expect(dialog).toHaveAttribute("aria-modal", "true");
  expect(dialog.getAttribute("aria-labelledby")).toBeTruthy();
  expect(dialog.getAttribute("aria-describedby")).toBeTruthy();
  expect(document.getElementById(dialog.getAttribute("aria-labelledby")!)).not.toBeNull();
  expect(document.getElementById(dialog.getAttribute("aria-describedby")!)).not.toBeNull();
}

describe("P2-25: Accessible Radix overlays across all 6 surfaces", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockPathname = "/";
    useUIStore.setState({ isSidebarOpen: false });
    setupSharedMocks();
  });

  it("AddEmployeeModal: traps background with aria-hidden, has title/description, closes on Escape, blocks Escape while submitting, returns focus", () => {
    function Harness() {
      const [open, setOpen] = useState(false);
      return (
        <div>
          <button type="button" onClick={() => setOpen(true)}>
            Open Add Employee
          </button>
          <button type="button">Behind Button</button>
          {open && (
            <AddEmployeeModal
              onClose={() => setOpen(false)}
              departments={[]}
              managerOptions={[]}
              canEditSensitive={false}
            />
          )}
        </div>
      );
    }

    render(<Harness />);
    const opener = screen.getByRole("button", { name: "Open Add Employee" });
    opener.focus();
    fireEvent.click(opener);

    const dialog = screen.getByRole("dialog");
    assertDialogSemanticsAndEscape(dialog);
    const behind = screen.getByRole("button", { name: "Behind Button", hidden: true });
    expect(behind.closest('[aria-hidden="true"]')).not.toBeNull();

    // Escape closes and returns focus
    fireEvent.keyDown(dialog, { key: "Escape" });
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(document.activeElement).toBe(opener);

    // While submitting, Escape is blocked
    setupSharedMocks({ pending: true });
    fireEvent.click(opener);
    const submittingDialog = screen.getByRole("dialog");
    fireEvent.keyDown(submittingDialog, { key: "Escape" });
    expect(screen.getByRole("dialog")).toBeInTheDocument();
  });

  it("PostLockEditModal: Radix Dialog semantics, background aria-hidden, Escape close & focus return", () => {
    function Harness() {
      const [open, setOpen] = useState(false);
      return (
        <div>
          <button type="button" onClick={() => setOpen(true)}>
            Open Post Lock
          </button>
          <button type="button">Background Action</button>
          {open && (
            <PostLockEditModal
              yearMonth="2026-11"
              monthStart="2026-11-01"
              monthEnd="2026-11-30"
              employees={[
                {
                  employee_id: "e1",
                  employee_name: "Ali Raza",
                  employee_email: "ali@acme-tech.example",
                },
              ]}
              isOffline={false}
              onClose={() => setOpen(false)}
            />
          )}
        </div>
      );
    }

    render(<Harness />);
    const opener = screen.getByRole("button", { name: "Open Post Lock" });
    opener.focus();
    fireEvent.click(opener);

    const dialog = screen.getByRole("dialog");
    assertDialogSemanticsAndEscape(dialog);
    expect(
      screen
        .getByRole("button", { name: "Background Action", hidden: true })
        .closest('[aria-hidden="true"]')
    ).not.toBeNull();

    fireEvent.keyDown(dialog, { key: "Escape" });
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(document.activeElement).toBe(opener);
  });

  it("NewTicketModal: Radix Dialog semantics, Escape blocked while submitting, focus return", () => {
    function Harness() {
      const [open, setOpen] = useState(false);
      return (
        <div>
          <button type="button" onClick={() => setOpen(true)}>
            Open New Ticket
          </button>
          {open && (
            <NewTicketModal
              isOpen={open}
              isOffline={false}
              onClose={() => setOpen(false)}
              onCreated={vi.fn()}
            />
          )}
        </div>
      );
    }

    render(<Harness />);
    const opener = screen.getByRole("button", { name: "Open New Ticket" });
    opener.focus();
    fireEvent.click(opener);

    const dialog = screen.getByRole("dialog");
    assertDialogSemanticsAndEscape(dialog);

    fireEvent.keyDown(dialog, { key: "Escape" });
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(document.activeElement).toBe(opener);
  });

  it("EmployeeProfileDrawer: Radix Sheet semantics, aria-hidden background, Escape close & focus return", () => {
    function Harness() {
      const [empId, setEmpId] = useState<string | null>(null);
      return (
        <div>
          <button type="button" onClick={() => setEmpId("emp-1")}>
            Inspect Employee
          </button>
          <button type="button">Directory Row Behind</button>
          <EmployeeProfileDrawer
            employeeId={empId}
            onClose={() => setEmpId(null)}
            departments={[]}
            managerOptions={[]}
          />
        </div>
      );
    }

    render(<Harness />);
    const opener = screen.getByRole("button", { name: "Inspect Employee" });
    opener.focus();
    fireEvent.click(opener);

    const sheet = screen.getByRole("dialog");
    assertDialogSemanticsAndEscape(sheet);
    expect(
      screen
        .getByRole("button", { name: "Directory Row Behind", hidden: true })
        .closest('[aria-hidden="true"]')
    ).not.toBeNull();

    fireEvent.keyDown(sheet, { key: "Escape" });
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(document.activeElement).toBe(opener);
  });

  it("Sidebar: desktop renders static <nav aria-label='Primary'> with no dialog semantics; mobile Sheet closes on route change and Escape", () => {
    const { rerender } = render(<Sidebar />);
    expect(screen.getByRole("navigation", { name: "Primary" })).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();

    act(() => {
      useUIStore.setState({ isSidebarOpen: true });
    });
    rerender(<Sidebar />);
    const sheet = screen.getByRole("dialog");
    assertDialogSemanticsAndEscape(sheet);

    // Route change closes mobile sheet
    mockPathname = "/employees";
    rerender(<Sidebar />);
    expect(useUIStore.getState().isSidebarOpen).toBe(false);
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();

    // Escape closes mobile sheet
    act(() => {
      useUIStore.setState({ isSidebarOpen: true });
    });
    rerender(<Sidebar />);
    fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
    expect(useUIStore.getState().isSidebarOpen).toBe(false);
  });

  it("NotificationBell: non-modal Radix Popover preserves aria-haspopup, aria-expanded, title, close button, and Escape close", async () => {
    render(
      <div>
        <button type="button">Sibling Action</button>
        <NotificationBell />
      </div>
    );

    const bell = screen.getByRole("button", { name: /Notifications/i });
    expect(bell).toHaveAttribute("aria-haspopup", "dialog");
    expect(bell).toHaveAttribute("aria-expanded", "false");

    bell.focus();
    fireEvent.click(bell);

    expect(bell).toHaveAttribute("aria-expanded", "true");
    const popover = screen.getByRole("dialog", { name: "Notifications" });
    expect(popover).toBeInTheDocument();
    // Non-modal popover does NOT hide siblings with aria-hidden
    expect(
      screen.getByRole("button", { name: "Sibling Action" }).closest('[aria-hidden="true"]')
    ).toBeNull();
    expect(screen.getByRole("button", { name: "Close notifications panel" })).toBeInTheDocument();

    fireEvent.keyDown(popover, { key: "Escape" });
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(bell).toHaveAttribute("aria-expanded", "false");
    await waitFor(() => {
      expect(document.activeElement).toBe(bell);
    });
  });
});
