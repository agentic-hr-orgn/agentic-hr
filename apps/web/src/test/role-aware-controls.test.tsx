import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import type {
  EmployeeListResponse,
  EmployeeProfile,
  OrgChartResponse,
} from "@agentic-hr/contracts";
import EmployeesPage from "@/app/(dashboard)/employees/page";
import {
  EmployeeProfileDrawer,
  isDirectReportOfActor,
} from "@/components/employees/employee-profile-drawer";
import { OrgChartView } from "@/components/employees/org-chart-view";
import * as backendStatusHook from "@/hooks/use-backend-status";
import * as currentUserHook from "@/hooks/use-current-user";
import * as departmentsHook from "@/hooks/use-departments";
import * as employeesHook from "@/hooks/use-employees";

vi.mock("@/hooks/use-backend-status");
vi.mock("@/hooks/use-current-user");
vi.mock("@/hooks/use-departments");
vi.mock("@/hooks/use-employees");

type CurrentUserReturn = ReturnType<typeof currentUserHook.useCurrentUser>;
type BackendStatusReturn = ReturnType<typeof backendStatusHook.useBackendStatus>;
type EmployeesReturn = ReturnType<typeof employeesHook.useEmployees>;
type ProfileReturn = ReturnType<typeof employeesHook.useEmployeeProfile>;
type UpdateReturn = ReturnType<typeof employeesHook.useUpdateEmployee>;
type DocsReturn = ReturnType<typeof employeesHook.useEmployeeDocuments>;
type UploadDocReturn = ReturnType<typeof employeesHook.useUploadEmployeeDocument>;
type DownloadDocReturn = ReturnType<typeof employeesHook.useDownloadEmployeeDocument>;
type DeleteDocReturn = ReturnType<typeof employeesHook.useDeleteEmployeeDocument>;
type OrgChartReturn = ReturnType<typeof employeesHook.useOrgChart>;
type DeptsReturn = ReturnType<typeof departmentsHook.useDepartments>;

const MANAGER_EMP = {
  id: "emp-mgr",
  tenant_id: "t-acme",
  user_id: "u-mgr",
  employee_code: "EMP-M1",
  full_name: "Manager One",
  email: "manager@acme-tech.example",
  phone: "0300-0000001",
  department_id: "dept-1",
  department_name: "Engineering",
  manager_id: null,
  manager_name: null,
  job_title: "Engineering Manager",
  employment_type: "full_time",
  join_date: "2024-01-01",
  status: "active",
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
};

const DIRECT_REPORT_PROFILE: EmployeeProfile = {
  id: "emp-dr",
  tenant_id: "t-acme",
  user_id: "u-emp",
  employee_code: "EMP-E1",
  full_name: "Direct Report",
  email: "report@acme-tech.example",
  phone: "0300-1111111",
  department_id: "dept-1",
  department_name: "Engineering",
  manager_id: "emp-mgr",
  manager_name: "Manager One",
  manager_email: "manager@acme-tech.example",
  job_title: "Software Engineer",
  employment_type: "full_time",
  join_date: "2025-01-01",
  status: "active",
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
  can_view_sensitive: false,
  can_edit_sensitive: false,
  cnic: null,
  bank_account: null,
  cnic_masked: null,
  bank_account_masked: null,
};

const OTHER_EMP_PROFILE: EmployeeProfile = {
  ...DIRECT_REPORT_PROFILE,
  id: "emp-other",
  user_id: "u-other",
  full_name: "Other Employee",
  manager_id: "emp-other-mgr",
  manager_email: "other-mgr@acme-tech.example",
};

const REDACTED_LIST: EmployeeListResponse = {
  items: [
    {
      ...DIRECT_REPORT_PROFILE,
      email: null,
      phone: null,
      employee_code: null,
      user_id: null,
      join_date: null,
      leaving_date: null,
    },
  ],
  total: 1,
  page: 1,
  page_size: 15,
  total_pages: 1,
};

const ORG_CHART_DATA: OrgChartResponse = {
  total_employees: 1,
  roots: [
    {
      id: "emp-dr",
      employee_code: null,
      full_name: "Direct Report",
      job_title: "Software Engineer",
      department_name: "Engineering",
      status: "active",
      email: "hidden@acme-tech.example",
      manager_id: null,
      direct_reports_count: 0,
      children: [],
    },
  ],
  unassigned: [],
};

function mockUser(
  role: "owner" | "manager" | "employee",
  opts?: { isHrHead?: boolean; isPayrollAdmin?: boolean; userId?: string; email?: string }
) {
  vi.spyOn(currentUserHook, "useCurrentUser").mockReturnValue({
    data: {
      user_id: opts?.userId ?? `u-${role}`,
      clerk_user_id: `clerk-${role}`,
      email: opts?.email ?? `${role}@acme-tech.example`,
      name: `Test ${role}`,
      tenant_id: "t-acme",
      clerk_org_id: "org_acme",
      tenant_name: "Acme Tech Solutions",
      role,
      is_hr_head: opts?.isHrHead ?? false,
      is_payroll_admin: opts?.isPayrollAdmin ?? false,
      permissions: [role],
      tenant_timezone: "Asia/Karachi",
      ui_locale: "en",
    },
    isLoading: false,
    isError: false,
    error: null,
  } as unknown as CurrentUserReturn);
}

describe("P2-43: Role-aware employee controls matching Sprints 1–4 backend RBAC", () => {
  const updateMutateAsync = vi.fn();

  beforeEach(() => {
    vi.clearAllMocks();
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
    vi.spyOn(departmentsHook, "useDepartments").mockReturnValue({
      data: [
        {
          id: "dept-1",
          tenant_id: "t-acme",
          name: "Engineering",
          code: "ENG",
          employee_count: 2,
          created_at: "2026-01-01T00:00:00Z",
          updated_at: "2026-01-01T00:00:00Z",
        },
      ],
      isLoading: false,
    } as unknown as DeptsReturn);
    vi.spyOn(employeesHook, "useEmployees").mockReturnValue({
      data: {
        items: [MANAGER_EMP, DIRECT_REPORT_PROFILE],
        total: 2,
        page: 1,
        page_size: 15,
        total_pages: 1,
      },
      isLoading: false,
      isFetching: false,
      error: null,
      refetch: vi.fn(),
      dataUpdatedAt: Date.now(),
    } as unknown as EmployeesReturn);
    vi.spyOn(employeesHook, "useUpdateEmployee").mockReturnValue({
      mutateAsync: updateMutateAsync,
      isPending: false,
    } as unknown as UpdateReturn);
    vi.spyOn(employeesHook, "useEmployeeDocuments").mockReturnValue({
      data: [],
      isLoading: false,
      isFetching: false,
      error: null,
      refetch: vi.fn(),
    } as unknown as DocsReturn);
    vi.spyOn(employeesHook, "useUploadEmployeeDocument").mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as UploadDocReturn);
    vi.spyOn(employeesHook, "useDownloadEmployeeDocument").mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as DownloadDocReturn);
    vi.spyOn(employeesHook, "useDeleteEmployeeDocument").mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as DeleteDocReturn);
    vi.spyOn(employeesHook, "useOrgChart").mockReturnValue({
      data: ORG_CHART_DATA,
      isLoading: false,
      error: null,
      refetch: vi.fn(),
      isFetching: false,
    } as unknown as OrgChartReturn);
  });

  it("shows Add Employee strictly to Owner and HR Head (hidden for Payroll Admin, Manager, Employee)", () => {
    mockUser("owner", { isHrHead: true });
    const { rerender } = render(<EmployeesPage />);
    expect(screen.getByRole("button", { name: /Add Employee/i })).toBeInTheDocument();

    mockUser("employee", { isHrHead: true });
    rerender(<EmployeesPage />);
    expect(screen.getByRole("button", { name: /Add Employee/i })).toBeInTheDocument();

    mockUser("employee", { isPayrollAdmin: true });
    rerender(<EmployeesPage />);
    expect(screen.queryByRole("button", { name: /Add Employee/i })).not.toBeInTheDocument();

    mockUser("manager", { isHrHead: false });
    rerender(<EmployeesPage />);
    expect(screen.queryByRole("button", { name: /Add Employee/i })).not.toBeInTheDocument();

    mockUser("employee", { isHrHead: false });
    rerender(<EmployeesPage />);
    expect(screen.queryByRole("button", { name: /Add Employee/i })).not.toBeInTheDocument();
  });

  it("isDirectReportOfActor prefers selfEmp.id in managerOptions and falls back to manager_email only when absent", () => {
    const actor = {
      user_id: "u-mgr",
      clerk_user_id: "clerk-mgr",
      email: "manager@acme-tech.example",
      name: "Manager One",
      tenant_id: "t-acme",
      clerk_org_id: "org_acme",
      tenant_name: "Acme Tech",
      role: "manager",
      is_hr_head: false,
      is_payroll_admin: false,
      permissions: ["manager"],
    };

    // Exact selfEmp.id match in slice
    expect(isDirectReportOfActor(DIRECT_REPORT_PROFILE, actor, [MANAGER_EMP])).toBe(true);
    expect(isDirectReportOfActor(OTHER_EMP_PROFILE, actor, [MANAGER_EMP])).toBe(false);

    // Fallback to manager_email when manager is absent from paginated slice
    expect(isDirectReportOfActor(DIRECT_REPORT_PROFILE, actor, [])).toBe(true);
    expect(isDirectReportOfActor(OTHER_EMP_PROFILE, actor, [])).toBe(false);

    // Self is never a direct report
    expect(
      isDirectReportOfActor({ ...DIRECT_REPORT_PROFILE, user_id: "u-mgr" }, actor, [MANAGER_EMP])
    ).toBe(false);
  });

  it("Manager editing a direct report edits only phone & job_title, omits cnic doc option, and hides Edit on non-reports", async () => {
    mockUser("manager", { userId: "u-mgr", email: "manager@acme-tech.example" });
    updateMutateAsync.mockResolvedValueOnce(DIRECT_REPORT_PROFILE);

    vi.spyOn(employeesHook, "useEmployeeProfile").mockReturnValue({
      data: DIRECT_REPORT_PROFILE,
      isLoading: false,
      isFetching: false,
      error: null,
      refetch: vi.fn(),
    } as unknown as ProfileReturn);

    const { rerender } = render(
      <EmployeeProfileDrawer
        employeeId="emp-dr"
        onClose={vi.fn()}
        departments={[]}
        managerOptions={[MANAGER_EMP]}
      />
    );

    fireEvent.click(screen.getByRole("button", { name: /Edit Profile/i }));
    expect(screen.getByLabelText(/Full Name/i)).toBeDisabled();
    expect(screen.getByLabelText(/Phone/i)).not.toBeDisabled();
    expect(screen.getByLabelText(/Job Title/i)).not.toBeDisabled();

    fireEvent.change(screen.getByLabelText(/Phone/i), { target: { value: "0300-2222222" } });
    fireEvent.change(screen.getByLabelText(/Job Title/i), {
      target: { value: "Senior Engineer" },
    });
    fireEvent.click(screen.getByRole("button", { name: /Save Changes/i }));

    await waitFor(() => {
      expect(updateMutateAsync).toHaveBeenCalledTimes(1);
      expect(updateMutateAsync).toHaveBeenCalledWith({
        employeeId: "emp-dr",
        payload: {
          phone: "0300-2222222",
          job_title: "Senior Engineer",
        },
      });
    });

    // Document Vault omits CNIC for plain manager
    fireEvent.click(screen.getByRole("tab", { name: /Document Vault/i }));
    const docTypeSelect = screen.getByLabelText(/Document Type/i);
    expect(docTypeSelect).not.toHaveTextContent("CNIC");

    // Non-direct report hides Edit Profile
    vi.spyOn(employeesHook, "useEmployeeProfile").mockReturnValue({
      data: OTHER_EMP_PROFILE,
      isLoading: false,
      isFetching: false,
      error: null,
      refetch: vi.fn(),
    } as unknown as ProfileReturn);
    rerender(
      <EmployeeProfileDrawer
        employeeId="emp-other"
        onClose={vi.fn()}
        departments={[]}
        managerOptions={[MANAGER_EMP]}
      />
    );
    fireEvent.click(screen.getByRole("tab", { name: /Profile & PII/i }));
    expect(screen.queryByRole("button", { name: /Edit Profile/i })).not.toBeInTheDocument();
  });

  it("Payroll Admin sends only dirty cnic/bank_account without disabled core fields blocking submit", async () => {
    mockUser("employee", { isPayrollAdmin: true, userId: "u-pay" });
    updateMutateAsync.mockResolvedValueOnce(DIRECT_REPORT_PROFILE);

    vi.spyOn(employeesHook, "useEmployeeProfile").mockReturnValue({
      data: {
        ...DIRECT_REPORT_PROFILE,
        full_name: "",
        job_title: "",
        can_view_sensitive: true,
        can_edit_sensitive: true,
      },
      isLoading: false,
      isFetching: false,
      error: null,
      refetch: vi.fn(),
    } as unknown as ProfileReturn);

    render(
      <EmployeeProfileDrawer
        employeeId="emp-dr"
        onClose={vi.fn()}
        departments={[]}
        managerOptions={[MANAGER_EMP]}
      />
    );

    fireEvent.click(screen.getByRole("button", { name: /Edit Profile/i }));
    expect(screen.getByLabelText(/Full Name/i)).toBeDisabled();
    expect(screen.getByLabelText(/Job Title/i)).toBeDisabled();
    fireEvent.change(screen.getByLabelText(/Update CNIC/i), {
      target: { value: "42101-7654321-1" },
    });
    fireEvent.click(screen.getByRole("button", { name: /Save Changes/i }));

    await waitFor(() => {
      expect(updateMutateAsync).toHaveBeenCalledTimes(1);
      expect(updateMutateAsync).toHaveBeenCalledWith({
        employeeId: "emp-dr",
        payload: { cnic: "42101-7654321-1" },
      });
    });
  });

  it("renders Restricted placeholders with aria-labels for plain employees and omits Org Chart emails", () => {
    mockUser("employee", { userId: "u-other" });
    vi.spyOn(employeesHook, "useEmployees").mockReturnValue({
      data: REDACTED_LIST,
      isLoading: false,
      isFetching: false,
      error: null,
      refetch: vi.fn(),
      dataUpdatedAt: Date.now(),
    } as unknown as EmployeesReturn);

    render(<EmployeesPage />);
    expect(screen.getByLabelText("Work email restricted by role")).toHaveTextContent("Restricted");
    expect(screen.getByLabelText("Join date restricted by role")).toHaveTextContent("Restricted");

    render(<OrgChartView onSelectEmployee={vi.fn()} />);
    expect(screen.queryByText("hidden@acme-tech.example")).not.toBeInTheDocument();
  });
});
