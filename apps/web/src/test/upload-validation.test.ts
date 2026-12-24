import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { AttendanceImportTab } from "@/components/attendance/attendance-import-tab";
import { EmployeeProfileDrawer } from "@/components/employees/employee-profile-drawer";
import { Step2UploadPolicies } from "@/components/onboarding/step2-upload-policies";
import { Step4EmployeeImport } from "@/components/onboarding/step4-employee-import";
import { PolicyUploadForm } from "@/components/policies/policy-upload-form";
import * as attendanceHook from "@/hooks/use-attendance";
import * as currentUserHook from "@/hooks/use-current-user";
import * as employeeImportHook from "@/hooks/use-employee-import";
import * as employeesHook from "@/hooks/use-employees";
import * as policiesHook from "@/hooks/use-policies";
import {
  ATTENDANCE_IMPORT_RULES,
  EMPLOYEE_DOCUMENT_RULES,
  EMPLOYEE_IMPORT_RULES,
  POLICY_UPLOAD_RULES,
  validateUploadFile,
} from "@/lib/upload-validation";

vi.mock("@/hooks/use-current-user");
vi.mock("@/hooks/use-employees");
vi.mock("@/hooks/use-policies");
vi.mock("@/hooks/use-employee-import");
vi.mock("@/hooks/use-attendance");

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

function makeSizedFile(name: string, size: number, type: string): File {
  return new File([new Uint8Array(size)], name, { type });
}

describe("P3-24: validateUploadFile unit checks", () => {
  it("rejects zero-byte, limit+1, double extension, and MIME mismatch; accepts exact limit, uppercase .PDF, and empty Windows MIME", () => {
    // Zero-byte
    expect(
      validateUploadFile(makeSizedFile("doc.pdf", 0, "application/pdf"), POLICY_UPLOAD_RULES)
    ).toMatchObject({
      ok: false,
      code: "EMPTY",
    });

    // Exact 10 MB allowed
    expect(
      validateUploadFile(
        makeSizedFile("exact.pdf", POLICY_UPLOAD_RULES.maxBytes, "application/pdf"),
        POLICY_UPLOAD_RULES
      )
    ).toEqual({ ok: true });

    // Limit + 1 byte rejected
    expect(
      validateUploadFile(
        makeSizedFile("over.pdf", POLICY_UPLOAD_RULES.maxBytes + 1, "application/pdf"),
        POLICY_UPLOAD_RULES
      )
    ).toMatchObject({ ok: false, code: "TOO_LARGE" });

    // Uppercase extension allowed
    expect(
      validateUploadFile(
        makeSizedFile("HANDBOOK.PDF", 1024, "application/pdf"),
        POLICY_UPLOAD_RULES
      )
    ).toEqual({ ok: true });

    // Double extension rejected
    expect(
      validateUploadFile(
        makeSizedFile("evil.pdf.exe", 1024, "application/pdf"),
        POLICY_UPLOAD_RULES
      )
    ).toMatchObject({ ok: false, code: "TYPE_NOT_ALLOWED" });

    // MIME mismatch rejected
    expect(
      validateUploadFile(makeSizedFile("handbook.pdf", 1024, "image/png"), POLICY_UPLOAD_RULES)
    ).toMatchObject({ ok: false, code: "TYPE_NOT_ALLOWED" });

    // Empty Windows MIME allowed when extension is valid
    expect(
      validateUploadFile(makeSizedFile("notes.docx", 1024, ""), EMPLOYEE_DOCUMENT_RULES)
    ).toEqual({ ok: true });

    // Import rules enforce 5 MB .xlsx
    expect(
      validateUploadFile(
        makeSizedFile("staff.xlsx", EMPLOYEE_IMPORT_RULES.maxBytes + 1, ""),
        EMPLOYEE_IMPORT_RULES
      )
    ).toMatchObject({ ok: false, code: "TOO_LARGE" });
    expect(
      validateUploadFile(
        makeSizedFile("attendance.xlsx", ATTENDANCE_IMPORT_RULES.maxBytes, ""),
        ATTENDANCE_IMPORT_RULES
      )
    ).toEqual({ ok: true });
  });
});

describe("P3-24: all 5 upload surfaces block rejected files before calling API spies", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.spyOn(currentUserHook, "useCurrentUser").mockReturnValue({
      data: OWNER_USER,
      isLoading: false,
      error: null,
    } as unknown as ReturnType<typeof currentUserHook.useCurrentUser>);
  });

  it("EmployeeProfileDrawer blocks 12 MB PDF before calling uploadDoc.mutateAsync", () => {
    const uploadSpy = vi.fn();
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
      isPending: false,
    } as unknown as ReturnType<typeof employeesHook.useUpdateEmployee>);
    vi.spyOn(employeesHook, "useEmployeeDocuments").mockReturnValue({
      data: [],
      isLoading: false,
      error: null,
    } as unknown as ReturnType<typeof employeesHook.useEmployeeDocuments>);
    vi.spyOn(employeesHook, "useUploadEmployeeDocument").mockReturnValue({
      mutateAsync: uploadSpy,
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

    render(
      React.createElement(EmployeeProfileDrawer, {
        employeeId: "emp-1",
        onClose: vi.fn(),
        departments: [],
        managerOptions: [],
      })
    );

    fireEvent.click(screen.getByRole("tab", { name: /Document Vault/i }));
    const fileInput = screen.getByLabelText(/File \(PDF, PNG, JPEG, DOCX/i);
    fireEvent.change(fileInput, {
      target: { files: [makeSizedFile("big.pdf", 12 * 1024 * 1024, "application/pdf")] },
    });
    expect(screen.getAllByText(/exceeds the 10 MB limit/i).length).toBeGreaterThanOrEqual(1);
    fireEvent.click(screen.getByRole("button", { name: /Upload Document/i }));
    expect(uploadSpy).not.toHaveBeenCalled();
  });

  it("PolicyUploadForm blocks double-extension .pdf.exe before calling uploadPolicy.mutateAsync", () => {
    const uploadSpy = vi.fn();
    vi.spyOn(policiesHook, "useUploadPolicy").mockReturnValue({
      mutateAsync: uploadSpy,
      isPending: false,
    } as unknown as ReturnType<typeof policiesHook.useUploadPolicy>);

    render(React.createElement(PolicyUploadForm, { canManage: true, isOffline: false }));
    const input = screen.getByLabelText(/Document File/i);
    fireEvent.change(input, {
      target: { files: [makeSizedFile("policy.pdf.exe", 512, "application/pdf")] },
    });
    expect(screen.getAllByText(/Unsupported file format/i).length).toBeGreaterThanOrEqual(1);
    fireEvent.click(screen.getByRole("button", { name: /Upload Policy/i }));
    expect(uploadSpy).not.toHaveBeenCalled();
  });

  it("Step2UploadPolicies blocks oversized policy before calling uploadMutation.mutateAsync", () => {
    const uploadSpy = vi.fn();
    vi.spyOn(policiesHook, "usePolicies").mockReturnValue({
      data: [],
      isLoading: false,
      error: null,
    } as unknown as ReturnType<typeof policiesHook.usePolicies>);
    vi.spyOn(policiesHook, "useUploadPolicy").mockReturnValue({
      mutateAsync: uploadSpy,
      isPending: false,
    } as unknown as ReturnType<typeof policiesHook.useUploadPolicy>);
    vi.spyOn(policiesHook, "useDeletePolicy").mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as ReturnType<typeof policiesHook.useDeletePolicy>);

    render(
      React.createElement(Step2UploadPolicies, {
        isSavingStep: false,
        onBack: vi.fn(),
        onSaveAndContinue: vi.fn(),
      })
    );
    const input = screen.getByLabelText(/Select Policy File/i);
    fireEvent.change(input, {
      target: { files: [makeSizedFile("too-big.pdf", 11 * 1024 * 1024, "application/pdf")] },
    });
    expect(screen.getAllByText(/exceeds the 10 MB limit/i).length).toBeGreaterThanOrEqual(1);
    expect(uploadSpy).not.toHaveBeenCalled();
  });

  it("Step4EmployeeImport blocks 6 MB .xlsx before calling validateImport.mutateAsync", () => {
    const validateSpy = vi.fn();
    vi.spyOn(employeeImportHook, "useDownloadImportTemplate").mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as ReturnType<typeof employeeImportHook.useDownloadImportTemplate>);
    vi.spyOn(employeeImportHook, "useValidateEmployeeImport").mockReturnValue({
      mutateAsync: validateSpy,
      isPending: false,
    } as unknown as ReturnType<typeof employeeImportHook.useValidateEmployeeImport>);
    vi.spyOn(employeeImportHook, "useDownloadImportErrorReport").mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as ReturnType<typeof employeeImportHook.useDownloadImportErrorReport>);
    vi.spyOn(employeeImportHook, "useCommitEmployeeImport").mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as ReturnType<typeof employeeImportHook.useCommitEmployeeImport>);

    render(
      React.createElement(Step4EmployeeImport, {
        isSavingStep: false,
        onBack: vi.fn(),
        onSaveAndContinue: vi.fn(),
      })
    );
    const input = screen.getByLabelText(/Upload filled employee Excel workbook/i);
    fireEvent.change(input, {
      target: { files: [makeSizedFile("staff.xlsx", 6 * 1024 * 1024, "")] },
    });
    expect(screen.getByText(/exceeds the 5 MB limit/i)).toBeInTheDocument();
    expect(validateSpy).not.toHaveBeenCalled();
  });

  it("AttendanceImportTab blocks zero-byte .xlsx before calling validateMutation.mutateAsync", () => {
    const validateSpy = vi.fn();
    vi.spyOn(attendanceHook, "useValidateAttendanceImport").mockReturnValue({
      mutateAsync: validateSpy,
      isPending: false,
    } as unknown as ReturnType<typeof attendanceHook.useValidateAttendanceImport>);
    vi.spyOn(attendanceHook, "useCommitAttendanceImport").mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as ReturnType<typeof attendanceHook.useCommitAttendanceImport>);

    render(React.createElement(AttendanceImportTab, { canManage: true, isOffline: false }));
    const input = screen.getByLabelText(/Upload attendance Excel workbook/i);
    fireEvent.change(input, {
      target: { files: [makeSizedFile("empty.xlsx", 0, "")] },
    });
    expect(screen.getByText(/empty \(0 bytes\)/i)).toBeInTheDocument();
    expect(validateSpy).not.toHaveBeenCalled();
  });
});
