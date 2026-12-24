import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { LeaveAttendanceConfigPanel } from "@/components/leave/leave-attendance-config-panel";
import * as employeesHook from "@/hooks/use-employees";
import * as leaveHook from "@/hooks/use-leave";
import { parseDecimal } from "@/lib/form-utils";

vi.mock("@/hooks/use-employees");
vi.mock("@/hooks/use-leave");

function setupMocks(createLeaveTypeSpy = vi.fn().mockResolvedValue({ id: "lt-1", name: "Study" })) {
  vi.spyOn(employeesHook, "useEmployees").mockReturnValue({
    data: { items: [], total: 0, page: 1, page_size: 100, total_pages: 1 },
    isLoading: false,
    error: null,
  } as unknown as ReturnType<typeof employeesHook.useEmployees>);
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
    mutateAsync: createLeaveTypeSpy,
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
  return createLeaveTypeSpy;
}

describe("P3-26: strict numeric state & paid zero-allowance confirmation", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("parseDecimal rejects empty, scientific notation, negatives, NaN, Infinity, commas, and >2 decimals", () => {
    for (const bad of ["", "   ", "1e3", "-1", "NaN", "Infinity", "12,5", "1.234", "."]) {
      const res = parseDecimal(bad, { min: 0, max: 365, decimals: 2, label: "Annual Days" });
      expect(res.ok, `Expected "${bad}" to be rejected`).toBe(false);
    }

    expect(parseDecimal("0", { min: 0, max: 365, decimals: 2 })).toEqual({
      ok: true,
      value: 0,
      normalized: "0",
    });
    expect(parseDecimal("12.50", { min: 0, max: 365, decimals: 2 })).toEqual({
      ok: true,
      value: 12.5,
      normalized: "12.50",
    });
  });

  it.each(["", "1e3", "-1", "NaN", "12,5", "1.234"])(
    "rejects invalid Annual Days value '%s' without coercing to 0 or submitting",
    async (badValue) => {
      const createSpy = setupMocks();
      render(<LeaveAttendanceConfigPanel canManage={true} isOffline={false} />);

      fireEvent.change(screen.getByLabelText("Code"), { target: { value: "study_test" } });
      fireEvent.change(screen.getByLabelText("Display Name"), { target: { value: "Study Leave" } });
      fireEvent.change(screen.getByLabelText("Annual Days"), { target: { value: badValue } });
      fireEvent.click(screen.getByRole("button", { name: /Add Type/i }));

      await waitFor(() => {
        expect(screen.getByLabelText("Annual Days")).toHaveAttribute("aria-invalid", "true");
      });
      expect(createSpy).not.toHaveBeenCalled();
    }
  );

  it("requires confirmation checkbox for paid 0-allowance and sends confirm_zero_allowance: true when checked", async () => {
    const createSpy = setupMocks();
    render(<LeaveAttendanceConfigPanel canManage={true} isOffline={false} />);

    fireEvent.change(screen.getByLabelText("Code"), { target: { value: "paid_zero" } });
    fireEvent.change(screen.getByLabelText("Display Name"), { target: { value: "Special Paid" } });
    fireEvent.change(screen.getByLabelText("Annual Days"), { target: { value: "0" } });

    const confirmCheckbox = screen.getByLabelText(
      /This leave type intentionally has no annual allowance/i
    );
    expect(confirmCheckbox).toBeInTheDocument();

    // Submit without checking confirmation -> blocked
    fireEvent.click(screen.getByRole("button", { name: /Add Type/i }));
    await waitFor(() => {
      expect(confirmCheckbox).toHaveAttribute("aria-invalid", "true");
    });
    expect(createSpy).not.toHaveBeenCalled();

    // Check confirmation via click -> submits with confirm_zero_allowance: true
    fireEvent.click(confirmCheckbox);
    fireEvent.click(screen.getByRole("button", { name: /Add Type/i }));
    await waitFor(() => {
      expect(createSpy).toHaveBeenCalledWith(
        expect.objectContaining({
          code: "paid_zero",
          annual_allowance_days: 0,
          is_paid: true,
          confirm_zero_allowance: true,
        })
      );
    });
  });

  it("allows unpaid 0-allowance leave types without confirmation checkbox", async () => {
    const createSpy = setupMocks();
    render(<LeaveAttendanceConfigPanel canManage={true} isOffline={false} />);

    fireEvent.change(screen.getByLabelText("Code"), { target: { value: "sabbatical" } });
    fireEvent.change(screen.getByLabelText("Display Name"), { target: { value: "Sabbatical" } });
    fireEvent.change(screen.getByLabelText("Annual Days"), { target: { value: "0" } });

    fireEvent.click(screen.getByLabelText("Paid leave type"));
    expect(
      screen.queryByLabelText(/This leave type intentionally has no annual allowance/i)
    ).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /Add Type/i }));
    await waitFor(() => {
      expect(createSpy).toHaveBeenCalledWith(
        expect.objectContaining({
          code: "sabbatical",
          annual_allowance_days: 0,
          is_paid: false,
          confirm_zero_allowance: false,
        })
      );
    });
  });
});
