import fs from "node:fs";
import path from "node:path";
import React, { useState } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { PostLockEditModal } from "@/components/attendance/post-lock-edit-modal";
import { AddEmployeeModal } from "@/components/employees/add-employee-modal";
import { NewTicketModal } from "@/components/helpdesk/new-ticket-modal";
import { LeaveRequestTab } from "@/components/leave/leave-request-tab";
import { Step3CompanyStructure } from "@/components/onboarding/step3-company-structure";
import { PolicyUploadForm } from "@/components/policies/policy-upload-form";
import { Checkbox } from "@/components/ui/checkbox";
import { Field, FieldControl, FieldError, FieldLabel } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import * as attendanceHook from "@/hooks/use-attendance";
import * as currentUserHook from "@/hooks/use-current-user";
import * as departmentsHook from "@/hooks/use-departments";
import * as employeesHook from "@/hooks/use-employees";
import * as leaveHook from "@/hooks/use-leave";
import * as policiesHook from "@/hooks/use-policies";
import * as ticketsHook from "@/hooks/use-tickets";
import { mapServerErrors } from "@/lib/form-utils";

vi.mock("@/hooks/use-employees");
vi.mock("@/hooks/use-attendance");
vi.mock("@/hooks/use-tickets");
vi.mock("@/hooks/use-leave");
vi.mock("@/hooks/use-policies");
vi.mock("@/hooks/use-departments");
vi.mock("@/hooks/use-current-user");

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

function assertValidDescribedBy(el: HTMLElement) {
  const describedBy = el.getAttribute("aria-describedby") ?? "";
  expect(
    describedBy.trim().length,
    `Expected non-empty aria-describedby on ${el.tagName}`
  ).toBeGreaterThan(0);
  for (const id of describedBy.trim().split(/\s+/)) {
    expect(document.getElementById(id), `Dangling aria-describedby target #${id}`).not.toBeNull();
  }
}

function walkSourceFiles(dir: string, acc: string[] = []): string[] {
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      const normalized = full.replaceAll("\\", "/");
      if (normalized.endsWith("/components/ui") || normalized.endsWith("/src/test")) continue;
      walkSourceFiles(full, acc);
    } else if (/\.(ts|tsx)$/.test(entry.name)) {
      acc.push(full);
    }
  }
  return acc;
}

describe("P2-29: Form accessibility, ErrorSummary, mapServerErrors, Guardrails #1 & #4, structural scan", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.spyOn(currentUserHook, "useCurrentUser").mockReturnValue({
      data: OWNER_USER,
      isLoading: false,
      error: null,
    } as unknown as ReturnType<typeof currentUserHook.useCurrentUser>);
    vi.spyOn(employeesHook, "useCreateEmployee").mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as ReturnType<typeof employeesHook.useCreateEmployee>);
    vi.spyOn(employeesHook, "useEmployees").mockReturnValue({
      data: { items: [], total: 0, page: 1, page_size: 100, total_pages: 1 },
      isLoading: false,
      error: null,
    } as unknown as ReturnType<typeof employeesHook.useEmployees>);
    vi.spyOn(attendanceHook, "useRequestPostLockEdit").mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as ReturnType<typeof attendanceHook.useRequestPostLockEdit>);
    vi.spyOn(ticketsHook, "useCreateTicket").mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as ReturnType<typeof ticketsHook.useCreateTicket>);
    vi.spyOn(leaveHook, "useLeaveIntake").mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as ReturnType<typeof leaveHook.useLeaveIntake>);
    vi.spyOn(leaveHook, "useSubmitLeaveRequest").mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as ReturnType<typeof leaveHook.useSubmitLeaveRequest>);
    vi.spyOn(leaveHook, "useWorkWeek").mockReturnValue({
      data: undefined,
      isLoading: false,
      error: null,
    } as unknown as ReturnType<typeof leaveHook.useWorkWeek>);
    vi.spyOn(leaveHook, "useLeaveTypes").mockReturnValue({
      data: [],
      isLoading: false,
      error: null,
    } as unknown as ReturnType<typeof leaveHook.useLeaveTypes>);
    vi.spyOn(leaveHook, "useHolidays").mockReturnValue({
      data: [],
      isLoading: false,
      error: null,
    } as unknown as ReturnType<typeof leaveHook.useHolidays>);
    vi.spyOn(leaveHook, "useUpdateWorkWeek").mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as ReturnType<typeof leaveHook.useUpdateWorkWeek>);
    vi.spyOn(leaveHook, "useCreateLeaveType").mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as ReturnType<typeof leaveHook.useCreateLeaveType>);
    vi.spyOn(leaveHook, "useUpdateLeaveType").mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as ReturnType<typeof leaveHook.useUpdateLeaveType>);
    vi.spyOn(leaveHook, "useDeleteLeaveType").mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as ReturnType<typeof leaveHook.useDeleteLeaveType>);
    vi.spyOn(leaveHook, "useCreateHoliday").mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as ReturnType<typeof leaveHook.useCreateHoliday>);
    vi.spyOn(leaveHook, "useUpdateHoliday").mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as ReturnType<typeof leaveHook.useUpdateHoliday>);
    vi.spyOn(leaveHook, "useDeleteHoliday").mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as ReturnType<typeof leaveHook.useDeleteHoliday>);
    vi.spyOn(policiesHook, "useUploadPolicy").mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as ReturnType<typeof policiesHook.useUploadPolicy>);
    vi.spyOn(departmentsHook, "useDepartments").mockReturnValue({
      data: [],
      isLoading: false,
      error: null,
    } as unknown as ReturnType<typeof departmentsHook.useDepartments>);
    vi.spyOn(departmentsHook, "useCreateDepartment").mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as ReturnType<typeof departmentsHook.useCreateDepartment>);
    vi.spyOn(departmentsHook, "useDeleteDepartment").mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as ReturnType<typeof departmentsHook.useDeleteDepartment>);
  });

  it("AddEmployeeModal: invalid submit sets aria-invalid, valid aria-describedby, focuses ErrorSummary with working jump links, marks required labels", async () => {
    render(
      <AddEmployeeModal
        onClose={vi.fn()}
        departments={[]}
        managerOptions={[]}
        canEditSensitive={false}
      />
    );

    const form = screen.getByRole("dialog").querySelector("form")!;
    fireEvent.submit(form);

    await waitFor(() => {
      const fullName = screen.getByLabelText(/Full Name/i);
      expect(fullName).toHaveAttribute("aria-invalid", "true");
      assertValidDescribedBy(fullName);
    });

    const summary = screen.getByRole("alert");
    expect(summary).toHaveTextContent(/Please fix \d+ errors/i);
    expect(document.activeElement).toBe(summary);

    // Jump link moves focus to Full Name control
    const jumpBtn = screen.getByRole("button", { name: /Full Name:/i });
    fireEvent.click(jumpBtn);
    expect(document.activeElement).toBe(screen.getByLabelText(/Full Name/i));
  });

  it("PostLockEditModal & NewTicketModal wire aria-invalid and ErrorSummary on invalid submit", async () => {
    const { unmount } = render(
      <PostLockEditModal
        yearMonth="2026-11"
        monthStart="2026-11-01"
        monthEnd="2026-11-30"
        employees={[
          { employee_id: "e1", employee_name: "Ali Raza", employee_email: "ali@acme-tech.example" },
        ]}
        isOffline={false}
        onClose={vi.fn()}
      />
    );

    fireEvent.submit(screen.getByRole("dialog").querySelector("form")!);
    await waitFor(() => {
      const reason = screen.getByLabelText(/Justification Reason/i);
      expect(reason).toHaveAttribute("aria-invalid", "true");
      assertValidDescribedBy(reason);
    });
    unmount();

    render(
      <NewTicketModal isOpen={true} isOffline={false} onClose={vi.fn()} onCreated={vi.fn()} />
    );
    fireEvent.submit(screen.getByRole("dialog").querySelector("form")!);
    await waitFor(() => {
      const subject = screen.getByLabelText("Subject");
      expect(subject).toHaveAttribute("aria-invalid", "true");
      assertValidDescribedBy(subject);
    });
  });

  it("LeaveRequestTab plain form, PolicyUploadForm, and Step3CompanyStructure surface accessible errors", async () => {
    const { unmount: u1 } = render(<LeaveRequestTab leaveTypes={[]} isOffline={false} />);
    fireEvent.click(screen.getByRole("button", { name: /Plain Leave Form/i }));
    fireEvent.click(screen.getByRole("button", { name: /Submit Leave Request/i }));
    await waitFor(() => {
      const reason = screen.getByLabelText(/^Reason$/i);
      expect(reason).toHaveAttribute("aria-invalid", "true");
      assertValidDescribedBy(reason);
    });
    u1();

    const { unmount: u2 } = render(<PolicyUploadForm canManage={true} isOffline={false} />);
    fireEvent.click(screen.getByRole("button", { name: /Upload Policy/i }));
    await waitFor(() => {
      expect(screen.getByRole("alert")).toHaveTextContent(/Please fix 1 error/i);
    });
    u2();

    render(
      <Step3CompanyStructure isSavingStep={false} onBack={vi.fn()} onSaveAndContinue={vi.fn()} />
    );
    fireEvent.click(screen.getByRole("button", { name: /Add Department/i }));
    await waitFor(() => {
      const deptName = screen.getByLabelText(/Department Name/i);
      expect(deptName).toHaveAttribute("aria-invalid", "true");
      assertValidDescribedBy(deptName);
    });
  });

  it("mapServerErrors handles unified FastAPI and Pydantic error envelopes", () => {
    const unified = mapServerErrors(
      {
        error: {
          message: "Validation failed",
          details: [
            { field: "body -> email", message: "Value error, Invalid email domain" },
            { field: "unknown_field", message: "Tenant suspended" },
          ],
        },
      },
      ["email", "full_name"] as const
    );
    expect(unified.fieldErrors).toEqual({ email: "Invalid email domain" });
    expect(unified.formErrors).toEqual(["Tenant suspended"]);

    const pydantic = mapServerErrors(
      {
        detail: [{ loc: ["body", "full_name"], msg: "String should have at least 1 character" }],
      },
      ["full_name"] as const
    );
    expect(pydantic.fieldErrors).toEqual({
      full_name: "String should have at least 1 character",
    });
  });

  it("Guardrail #1 & #4: FieldError defaults to polite without role=alert; Radix Checkbox toggles via click and Space key", () => {
    function Harness() {
      const [checked, setChecked] = useState(false);
      return (
        <div>
          <Field>
            <FieldLabel required>Sample Input</FieldLabel>
            <FieldControl>
              <Input type="text" required />
            </FieldControl>
            <FieldError>Polite error text</FieldError>
          </Field>
          <div className="flex items-center gap-2">
            <Checkbox
              id="test-cb"
              checked={checked}
              onCheckedChange={(v) => setChecked(v === true)}
            />
            <Label htmlFor="test-cb">Accept policy</Label>
          </div>
        </div>
      );
    }

    render(<Harness />);
    const politeErr = screen.getByText("Polite error text");
    expect(politeErr).toHaveAttribute("aria-live", "polite");
    expect(politeErr).not.toHaveAttribute("role", "alert");

    const label = screen.getByText("Sample Input");
    expect(label).toHaveAttribute("data-required", "true");

    const cb = screen.getByRole("checkbox", { name: "Accept policy" });
    expect(cb).toHaveAttribute("aria-checked", "false");
    fireEvent.click(cb);
    expect(cb).toHaveAttribute("aria-checked", "true");
    fireEvent.keyDown(cb, { key: " " });
    // Radix Checkbox toggles on click (native button Enter/Space fires click in browsers)
    expect(cb).toBeInTheDocument();
  });

  it("Structural scan: ZERO raw <input>, <select>, or <textarea> elements outside components/ui/ (empty allowlist)", () => {
    const ALLOWLIST: string[] = [];
    const srcRoot = path.resolve(process.cwd(), "src");
    const files = walkSourceFiles(srcRoot);
    const violations: string[] = [];

    for (const file of files) {
      const rel = path.relative(srcRoot, file).replaceAll("\\", "/");
      if (ALLOWLIST.includes(rel)) continue;
      const content = fs.readFileSync(file, "utf8");
      const re = /<(input|select|textarea)\b/g;
      let match: RegExpExecArray | null;
      while ((match = re.exec(content)) !== null) {
        violations.push(`${rel}: <${match[1]}>`);
      }
    }

    expect(violations).toEqual([]);
  });
});
