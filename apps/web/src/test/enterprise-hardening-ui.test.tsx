import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import PoliciesPage from "@/app/(dashboard)/policies/page";
import { ToastProvider } from "@/components/ui/toast-provider";
import { EmployeeProfileDrawer } from "@/components/employees/employee-profile-drawer";
import { useToastStore } from "@/stores/toast-store";
import * as backendStatusHook from "@/hooks/use-backend-status";
import * as currentUserHook from "@/hooks/use-current-user";
import * as policiesHook from "@/hooks/use-policies";
import * as employeesHook from "@/hooks/use-employees";

vi.mock("@/hooks/use-backend-status");
vi.mock("@/hooks/use-current-user");
vi.mock("@/hooks/use-policies");
vi.mock("@/hooks/use-employees");

describe("Pre-Stage 5 Enterprise Hardening UI (Live Policies, Toasts & Drawer Focus)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    act(() => {
      useToastStore.getState().clearToasts();
    });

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

    vi.spyOn(currentUserHook, "useCurrentUser").mockReturnValue({
      data: {
        user_id: "u-owner",
        clerk_user_id: "user_owner",
        email: "owner@acme.internal",
        name: "Acme Owner",
        tenant_id: "t-acme",
        clerk_org_id: "org_acme",
        tenant_name: "Acme Tech Solutions",
        role: "owner",
        is_hr_head: true,
        is_payroll_admin: true,
        permissions: ["owner"],
        is_tenant_suspended: false,
      },
      isLoading: false,
      error: null,
    } as unknown as ReturnType<typeof currentUserHook.useCurrentUser>);

    vi.spyOn(policiesHook, "usePolicyReviewQueue").mockReturnValue({
      data: [],
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    } as unknown as ReturnType<typeof policiesHook.usePolicyReviewQueue>);

    vi.spyOn(policiesHook, "usePublishPolicy").mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as ReturnType<typeof policiesHook.usePublishPolicy>);

    vi.spyOn(policiesHook, "useReingestPolicy").mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as ReturnType<typeof policiesHook.useReingestPolicy>);

    vi.spyOn(policiesHook, "useSearchPolicies").mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
      data: undefined,
      error: null,
    } as unknown as ReturnType<typeof policiesHook.useSearchPolicies>);
  });

  it("PoliciesPage displays live uploaded policies, uploads a PDF with metadata, archives a policy, and triggers toasts", async () => {
    const uploadMutateAsync = vi.fn().mockResolvedValue({
      id: "pol-new",
      title: "Travel Policy 2026",
      doc_type: "company_policy",
      visibility: "all",
      version: 1,
      file_name: "travel.pdf",
      mime_type: "application/pdf",
      size_bytes: 2048,
      ingestion_status: "indexed",
      lifecycle_status: "draft",
      display_status: "READY_TO_PUBLISH",
      page_count: 2,
      progress_pct: 100,
      has_prompt_injection_warning: false,
      created_at: "2026-11-21T10:00:00+05:00",
    });
    const deleteMutateAsync = vi.fn().mockResolvedValue({ status: "archived", id: "pol-1" });

    vi.spyOn(policiesHook, "usePolicies").mockReturnValue({
      data: [
        {
          id: "pol-1",
          tenant_id: "t-acme",
          title: "Leave Handbook",
          doc_type: "company_policy",
          visibility: "all",
          version: 1,
          file_name: "leave.pdf",
          mime_type: "application/pdf",
          size_bytes: 1024,
          storage_provider: "local",
          storage_key: "t-acme/policies/leave.pdf",
          ingestion_status: "indexed",
          lifecycle_status: "draft",
          display_status: "READY_TO_PUBLISH",
          source: "upload",
          page_count: 1,
          progress_pct: 100,
          low_confidence_pages: [],
          has_prompt_injection_warning: false,
          created_at: "2026-11-20T09:00:00+05:00",
          updated_at: "2026-11-20T09:00:00+05:00",
        },
      ],
      isLoading: false,
      error: null,
      refetch: vi.fn(),
      isFetching: false,
    } as unknown as ReturnType<typeof policiesHook.usePolicies>);

    vi.spyOn(policiesHook, "useUploadPolicy").mockReturnValue({
      mutateAsync: uploadMutateAsync,
      isPending: false,
    } as unknown as ReturnType<typeof policiesHook.useUploadPolicy>);

    vi.spyOn(policiesHook, "useDeletePolicy").mockReturnValue({
      mutateAsync: deleteMutateAsync,
      isPending: false,
    } as unknown as ReturnType<typeof policiesHook.useDeletePolicy>);

    render(
      <>
        <PoliciesPage />
        <ToastProvider />
      </>
    );

    expect(screen.getByText(/Corporate Policy Library \(1\)/i)).toBeInTheDocument();
    expect(screen.getByText("Leave Handbook")).toBeInTheDocument();

    const fileInput = screen.getByLabelText(/Document File/i) as HTMLInputElement;
    const pdfFile = new File(["%PDF-1.4 content"], "travel.pdf", { type: "application/pdf" });
    fireEvent.change(fileInput, { target: { files: [pdfFile] } });
    fireEvent.change(screen.getByLabelText(/Policy Title/i), {
      target: { value: "Travel Policy 2026" },
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /^Upload Policy$/i }));
    });

    await waitFor(() => {
      expect(uploadMutateAsync).toHaveBeenCalledWith({
        file: pdfFile,
        title: "Travel Policy 2026",
        docType: "company_policy",
        visibility: "all",
        language: undefined,
        effectiveDate: undefined,
        source: "upload",
      });
    });
    expect(await screen.findByText("Policy uploaded")).toBeInTheDocument();

    // Cancel aborts archiving
    fireEvent.click(screen.getByRole("button", { name: /Archive policy Leave Handbook/i }));
    const cancelDialog = await screen.findByRole("alertdialog", {
      name: /Archive Corporate Policy/i,
    });
    fireEvent.click(within(cancelDialog).getByRole("button", { name: /^Cancel$/i }));
    expect(deleteMutateAsync).not.toHaveBeenCalled();

    // Confirm archives policy
    fireEvent.click(screen.getByRole("button", { name: /Archive policy Leave Handbook/i }));
    const confirmDialog = await screen.findByRole("alertdialog", {
      name: /Archive Corporate Policy/i,
    });
    await act(async () => {
      fireEvent.click(within(confirmDialog).getByRole("button", { name: /^Archive Policy$/i }));
    });
    await waitFor(() => {
      expect(deleteMutateAsync).toHaveBeenCalledWith("pol-1");
    });
    expect(await screen.findByText("Policy archived")).toBeInTheDocument();
  });

  it("PoliciesPage renders OfflineBanner when FastAPI backend is offline", () => {
    vi.spyOn(backendStatusHook, "useBackendStatus").mockReturnValue({
      status: "offline",
      health: null,
      isLive: false,
      isOffline: true,
      isChecking: false,
      useFakeIntegrations: true,
      refetch: vi.fn(),
      isFetching: false,
    } as unknown as ReturnType<typeof backendStatusHook.useBackendStatus>);

    vi.spyOn(policiesHook, "usePolicies").mockReturnValue({
      data: [],
      isLoading: false,
      error: new Error("OFFLINE: FastAPI backend is unreachable."),
      refetch: vi.fn(),
      isFetching: false,
    } as unknown as ReturnType<typeof policiesHook.usePolicies>);
    vi.spyOn(policiesHook, "useUploadPolicy").mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as ReturnType<typeof policiesHook.useUploadPolicy>);
    vi.spyOn(policiesHook, "useDeletePolicy").mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as ReturnType<typeof policiesHook.useDeletePolicy>);

    render(<PoliciesPage />);
    expect(
      screen.getByText(
        /Policy uploads, publishing, and live bilingual search require an active backend connection/i
      )
    ).toBeInTheDocument();
  });

  it("ToastProvider renders notifications and dismisses them on click", async () => {
    render(<ToastProvider />);
    act(() => {
      useToastStore.getState().pushToast({
        variant: "error",
        title: "Sync Alert",
        description: "Connection expired",
      });
    });

    expect(await screen.findByText("Sync Alert")).toBeInTheDocument();
    expect(screen.getByText("Connection expired")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Dismiss notification" }));
    expect(screen.queryByText("Sync Alert")).not.toBeInTheDocument();
  });

  it("EmployeeProfileDrawer returns keyboard focus to opener element when closed", () => {
    vi.spyOn(employeesHook, "useEmployeeProfile").mockReturnValue({
      data: {
        id: "emp-1",
        tenant_id: "t-acme",
        full_name: "Amina Siddiqui",
        email: "owner@acme.internal",
        job_title: "CEO",
        employment_type: "full_time",
        join_date: "2024-01-01",
        status: "active",
        created_at: "2024-01-01T10:00:00+05:00",
        updated_at: "2024-01-01T10:00:00+05:00",
        can_view_sensitive: true,
        can_edit_sensitive: true,
        cnic: "42101-1234567-1",
        bank_account: "PK36HABB0000111122223333",
      },
      isLoading: false,
      error: null,
    } as unknown as ReturnType<typeof employeesHook.useEmployeeProfile>);
    vi.spyOn(employeesHook, "useUpdateEmployee").mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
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

    function Harness() {
      const [openId, setOpenId] = React.useState<string | null>(null);
      return (
        <div>
          <button type="button" onClick={() => setOpenId("emp-1")}>
            Open Drawer Trigger
          </button>
          <EmployeeProfileDrawer
            employeeId={openId}
            onClose={() => setOpenId(null)}
            departments={[]}
            managerOptions={[]}
          />
        </div>
      );
    }

    render(<Harness />);
    const triggerBtn = screen.getByRole("button", { name: "Open Drawer Trigger" });
    triggerBtn.focus();
    fireEvent.click(triggerBtn);

    const dialog = screen.getByRole("dialog");
    expect(document.activeElement).toBe(dialog);

    fireEvent.click(screen.getByRole("button", { name: "Close employee profile drawer" }));
    expect(document.activeElement).toBe(triggerBtn);
  });
});
