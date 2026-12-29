"use client";

import React, { useEffect, useId, useMemo, useState } from "react";
import { useForm, useWatch, type FieldErrors } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { z } from "@/lib/zod";
import { CalendarClock, CheckCircle2, Plus, Save, Trash2, XCircle } from "lucide-react";
import type { LeaveTypeResponse } from "@agentic-hr/contracts";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Checkbox } from "@/components/ui/checkbox";
import { ErrorSummary, type ErrorSummaryItem } from "@/components/ui/error-summary";
import { Field, FieldControl, FieldError, FieldLabel } from "@/components/ui/field";
import {
  Form,
  FormControl,
  FormField,
  FormItem,
  FormLabel,
  FormMessage,
} from "@/components/ui/form";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Select } from "@/components/ui/select";
import { formatDays, toNumericDays } from "@/components/leave/leave-status-badges";
import { useEmployees } from "@/hooks/use-employees";
import {
  useCreateHoliday,
  useCreateLeaveType,
  useDeleteHoliday,
  useDeleteLeaveType,
  useHolidays,
  useLeaveTypes,
  useUpdateHoliday,
  useUpdateLeaveType,
  useUpdateWorkWeek,
  useWorkWeek,
} from "@/hooks/use-leave";
import { mapErrorToForm, parseDecimal } from "@/lib/form-utils";
import { describeApiError, formatApiErrorMessage } from "@/lib/api-errors";
import { isAbortError } from "@/lib/api-request";
import {
  countCodePoints,
  MAX_HOLIDAY_NAME_CHARS,
  MAX_LEAVE_TYPE_CODE_CHARS,
  MAX_LEAVE_TYPE_NAME_CHARS,
} from "@/lib/limits";
import { useToastStore } from "@/stores/toast-store";

export interface LeaveConfigWizardSnapshot {
  weekends: string[];
  probation_months: number;
  check_in_enabled: boolean;
  leave_rules: Record<string, unknown>;
  holidays: Array<{ date: string; name: string }>;
}

interface LeaveAttendanceConfigPanelProps {
  mode?: "settings" | "wizard";
  canManage: boolean;
  isOffline?: boolean;
  onConfigSnapshotChange?: (snapshot: LeaveConfigWizardSnapshot) => void;
}

const WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"];

const workWeekSchema = z.object({
  probation_months: z.string().superRefine((val, ctx) => {
    const res = parseDecimal(val, { min: 0, max: 24, decimals: 0, label: "Probation (Months)" });
    if (!res.ok) ctx.addIssue({ code: "custom", message: res.message });
  }),
  max_team_absent_pct: z.string().superRefine((val, ctx) => {
    const res = parseDecimal(val, { min: 0, max: 100, decimals: 2, label: "Max Team Absent (%)" });
    if (!res.ok) ctx.addIssue({ code: "custom", message: res.message });
  }),
  min_team_present: z.string().superRefine((val, ctx) => {
    const res = parseDecimal(val, { min: 0, max: 1000, decimals: 0, label: "Min Team Present" });
    if (!res.ok) ctx.addIssue({ code: "custom", message: res.message });
  }),
  backup_approver_user_id: z.string(),
});

type WorkWeekFormValues = z.infer<typeof workWeekSchema>;

const WORK_WEEK_FIELDS: readonly (keyof WorkWeekFormValues)[] = [
  "probation_months",
  "max_team_absent_pct",
  "min_team_present",
  "backup_approver_user_id",
];

const WORK_WEEK_LABELS: Record<keyof WorkWeekFormValues, string> = {
  probation_months: "Probation (Months)",
  max_team_absent_pct: "Max Team Absent (%)",
  min_team_present: "Min Team Present",
  backup_approver_user_id: "Backup Approver",
};

const addLeaveTypeSchema = z
  .object({
    code: z
      .string()
      .trim()
      .min(1, "Leave type code is required.")
      .refine(
        (v) => countCodePoints(v) <= MAX_LEAVE_TYPE_CODE_CHARS,
        `Code must be at most ${MAX_LEAVE_TYPE_CODE_CHARS} characters.`
      ),
    name: z
      .string()
      .trim()
      .min(1, "Display name is required.")
      .refine(
        (v) => countCodePoints(v) <= MAX_LEAVE_TYPE_NAME_CHARS,
        `Display name must be at most ${MAX_LEAVE_TYPE_NAME_CHARS} characters.`
      ),
    annual_allowance_days: z.string().superRefine((val, ctx) => {
      const res = parseDecimal(val, { min: 0, max: 365, decimals: 2, label: "Annual Days" });
      if (!res.ok) ctx.addIssue({ code: "custom", message: res.message });
    }),
    accrual_mode: z.enum(["upfront", "monthly"]),
    carry_forward_cap_days: z.string().superRefine((val, ctx) => {
      const res = parseDecimal(val, {
        min: 0,
        max: 365,
        decimals: 2,
        label: "Carry-forward cap days",
      });
      if (!res.ok) ctx.addIssue({ code: "custom", message: res.message });
    }),
    is_paid: z.boolean(),
    confirm_zero_allowance: z.boolean(),
  })
  .superRefine((vals, ctx) => {
    const parsedDays = parseDecimal(vals.annual_allowance_days, {
      min: 0,
      max: 365,
      decimals: 2,
      label: "Annual Days",
    });
    if (vals.is_paid && parsedDays.ok && parsedDays.value === 0 && !vals.confirm_zero_allowance) {
      ctx.addIssue({
        code: "custom",
        path: ["confirm_zero_allowance"],
        message: "Confirm that this paid leave type intentionally has no annual allowance.",
      });
    }
  });

type AddLeaveTypeFormValues = z.infer<typeof addLeaveTypeSchema>;

const LEAVE_TYPE_FIELDS: readonly (keyof AddLeaveTypeFormValues)[] = [
  "code",
  "name",
  "annual_allowance_days",
  "accrual_mode",
  "carry_forward_cap_days",
  "is_paid",
  "confirm_zero_allowance",
];

const LEAVE_TYPE_LABELS: Record<keyof AddLeaveTypeFormValues, string> = {
  code: "Code",
  name: "Display Name",
  annual_allowance_days: "Annual Days",
  accrual_mode: "Accrual mode",
  carry_forward_cap_days: "Carry-forward cap days",
  is_paid: "Paid leave type",
  confirm_zero_allowance: "Zero-allowance confirmation",
};

const addHolidaySchema = z.object({
  holiday_date: z.string().regex(/^\d{4}-\d{2}-\d{2}$/, "Holiday date is required."),
  name: z
    .string()
    .trim()
    .min(1, "Holiday name is required.")
    .refine(
      (v) => countCodePoints(v) <= MAX_HOLIDAY_NAME_CHARS,
      `Holiday name must be at most ${MAX_HOLIDAY_NAME_CHARS} characters.`
    ),
  is_optional: z.boolean(),
});

type AddHolidayFormValues = z.infer<typeof addHolidaySchema>;

const HOLIDAY_FIELDS: readonly (keyof AddHolidayFormValues)[] = [
  "holiday_date",
  "name",
  "is_optional",
];

const HOLIDAY_LABELS: Record<keyof AddHolidayFormValues, string> = {
  holiday_date: "Holiday Date",
  name: "Holiday Name",
  is_optional: "Optional Holiday",
};

export function LeaveAttendanceConfigPanel({
  mode = "settings",
  canManage,
  isOffline = false,
  onConfigSnapshotChange,
}: LeaveAttendanceConfigPanelProps) {
  const isPaidCheckboxId = useId();
  const confirmZeroCheckboxId = useId();
  const optionalHolidayCheckboxId = useId();

  // Deterministic SSR year synced to actual client year after mount (prevents React hydration #418)
  const [holidayYear, setHolidayYear] = useState<number>(2026);
  const [holidayYearInput, setHolidayYearInput] = useState<string>("2026");
  const [holidayYearError, setHolidayYearError] = useState<string | null>(null);
  useEffect(() => {
    const currentYear = new Date().getFullYear();
    setHolidayYear(currentYear);
    setHolidayYearInput(String(currentYear));
  }, []);

  const { data: workWeek, error: wwError } = useWorkWeek(!isOffline);
  const { data: leaveTypes = [] } = useLeaveTypes(false, !isOffline);
  const { data: holidays = [] } = useHolidays(holidayYear, !isOffline);

  const { data: employeeList } = useEmployees({ pageSize: 100, enabled: canManage && !isOffline });

  const updateWorkWeek = useUpdateWorkWeek();
  const createLeaveType = useCreateLeaveType();
  const updateLeaveType = useUpdateLeaveType();
  const deleteLeaveType = useDeleteLeaveType();
  const createHoliday = useCreateHoliday();
  const updateHoliday = useUpdateHoliday();
  const deleteHoliday = useDeleteHoliday();
  const pushToast = useToastStore((s) => s.pushToast);

  const [weekendDays, setWeekendDays] = useState<string[]>(["Saturday", "Sunday"]);
  const [checkInEnabled, setCheckInEnabled] = useState<boolean>(true);
  const [localError, setLocalError] = useState<string | null>(null);
  const [localSuccess, setLocalSuccess] = useState<string | null>(null);

  const [wwServerErrors, setWwServerErrors] = useState<string[]>([]);
  const [wwSubmitAttempt, setWwSubmitAttempt] = useState(0);

  const [ltServerErrors, setLtServerErrors] = useState<string[]>([]);
  const [ltSubmitAttempt, setLtSubmitAttempt] = useState(0);

  const [holServerErrors, setHolServerErrors] = useState<string[]>([]);
  const [holSubmitAttempt, setHolSubmitAttempt] = useState(0);

  const [editingHolidayId, setEditingHolidayId] = useState<string | null>(null);
  const [editHolidayName, setEditHolidayName] = useState("");
  const [editHolidayError, setEditHolidayError] = useState<string | null>(null);

  const workWeekForm = useForm<WorkWeekFormValues>({
    resolver: zodResolver(workWeekSchema),
    shouldFocusError: false,
    defaultValues: {
      probation_months: "3",
      max_team_absent_pct: "30",
      min_team_present: "1",
      backup_approver_user_id: "",
    },
  });

  const leaveTypeForm = useForm<AddLeaveTypeFormValues>({
    resolver: zodResolver(addLeaveTypeSchema),
    shouldFocusError: false,
    defaultValues: {
      code: "",
      name: "",
      annual_allowance_days: "10",
      accrual_mode: "upfront",
      carry_forward_cap_days: "0",
      is_paid: true,
      confirm_zero_allowance: false,
    },
  });

  const holidayForm = useForm<AddHolidayFormValues>({
    resolver: zodResolver(addHolidaySchema),
    shouldFocusError: false,
    defaultValues: {
      holiday_date: "",
      name: "",
      is_optional: false,
    },
  });

  const watchedAllowance = useWatch({
    control: leaveTypeForm.control,
    name: "annual_allowance_days",
  });
  const watchedIsPaid = useWatch({
    control: leaveTypeForm.control,
    name: "is_paid",
  });
  const parsedWatchedAllowance = parseDecimal(watchedAllowance, {
    min: 0,
    max: 365,
    decimals: 2,
    label: "Annual Days",
  });
  const requiresZeroConfirm =
    watchedIsPaid && parsedWatchedAllowance.ok && parsedWatchedAllowance.value === 0;

  useEffect(() => {
    if (!workWeek) return;
    setWeekendDays(
      Array.isArray(workWeek.weekend_days) && workWeek.weekend_days.length > 0
        ? workWeek.weekend_days
        : ["Saturday", "Sunday"]
    );
    workWeekForm.reset({
      probation_months: String(workWeek.probation_months ?? 3),
      max_team_absent_pct: String(workWeek.max_team_absent_pct ?? "30"),
      min_team_present: String(workWeek.min_team_present ?? 1),
      backup_approver_user_id: workWeek.backup_approver_user_id ?? "",
    });
    setCheckInEnabled(workWeek.check_in_enabled ?? true);
  }, [workWeek, workWeekForm]);

  const watchedProbationStr = useWatch({
    control: workWeekForm.control,
    name: "probation_months",
  });
  useEffect(() => {
    if (!onConfigSnapshotChange) return;
    const byCode: Record<string, number> = {};
    let maxCarry = 0;
    for (const lt of leaveTypes) {
      byCode[`${lt.code}_days`] = toNumericDays(lt.annual_allowance_days);
      const cf = toNumericDays(lt.carry_forward_cap_days);
      if (cf > maxCarry) maxCarry = cf;
    }
    const parsedProbation = parseDecimal(watchedProbationStr, { min: 0, max: 24, decimals: 0 });
    onConfigSnapshotChange({
      weekends: weekendDays,
      probation_months: parsedProbation.ok ? parsedProbation.value : 3,
      check_in_enabled: checkInEnabled,
      leave_rules: {
        ...byCode,
        carry_forward_max: maxCarry,
      },
      holidays: holidays.map((h) => ({ date: h.holiday_date, name: h.name })),
    });
  }, [
    weekendDays,
    watchedProbationStr,
    checkInEnabled,
    leaveTypes,
    holidays,
    onConfigSnapshotChange,
  ]);

  const backupCandidates = (employeeList?.items ?? []).filter((emp) => Boolean(emp.user_id));

  const wwSummaryItems: ErrorSummaryItem[] = useMemo(() => {
    const items: ErrorSummaryItem[] = [];
    for (const key of WORK_WEEK_FIELDS) {
      const err = workWeekForm.formState.errors[key];
      if (!err?.message) continue;
      const el = document.querySelector<HTMLElement>(
        `[data-work-week-form="true"] [name="${key}"]`
      );
      items.push({
        fieldId: el?.id || undefined,
        label: WORK_WEEK_LABELS[key],
        message: String(err.message),
      });
    }
    for (const msg of wwServerErrors) {
      items.push({ message: msg });
    }
    return items;
  }, [workWeekForm.formState.errors, wwServerErrors]);

  const ltSummaryItems: ErrorSummaryItem[] = useMemo(() => {
    const items: ErrorSummaryItem[] = [];
    for (const key of LEAVE_TYPE_FIELDS) {
      const err = leaveTypeForm.formState.errors[key];
      if (!err?.message) continue;
      const el =
        key === "confirm_zero_allowance"
          ? document.getElementById(confirmZeroCheckboxId)
          : document.querySelector<HTMLElement>(
              `[data-add-leave-type-form="true"] [name="${key}"]`
            );
      items.push({
        fieldId: el?.id || undefined,
        label: LEAVE_TYPE_LABELS[key],
        message: String(err.message),
      });
    }
    for (const msg of ltServerErrors) {
      items.push({ message: msg });
    }
    return items;
  }, [leaveTypeForm.formState.errors, ltServerErrors, confirmZeroCheckboxId]);

  const holSummaryItems: ErrorSummaryItem[] = useMemo(() => {
    const items: ErrorSummaryItem[] = [];
    for (const key of HOLIDAY_FIELDS) {
      const err = holidayForm.formState.errors[key];
      if (!err?.message) continue;
      const el = document.querySelector<HTMLElement>(
        `[data-add-holiday-form="true"] [name="${key}"]`
      );
      items.push({
        fieldId: el?.id || undefined,
        label: HOLIDAY_LABELS[key],
        message: String(err.message),
      });
    }
    for (const msg of holServerErrors) {
      items.push({ message: msg });
    }
    return items;
  }, [holidayForm.formState.errors, holServerErrors]);

  const toggleWeekendDay = (day: string) => {
    if (!canManage) return;
    setWeekendDays((prev) => {
      if (prev.includes(day)) {
        return prev.length > 1 ? prev.filter((d) => d !== day) : prev;
      }
      return [...prev, day];
    });
  };

  const handleSaveWorkWeek = async (values: WorkWeekFormValues) => {
    if (!canManage || updateWorkWeek.isPending || isOffline) return;
    setLocalError(null);
    setLocalSuccess(null);
    setWwServerErrors([]);

    const probation = parseDecimal(values.probation_months, { min: 0, max: 24, decimals: 0 });
    const maxAbsent = parseDecimal(values.max_team_absent_pct, { min: 0, max: 100, decimals: 2 });
    const minPresent = parseDecimal(values.min_team_present, { min: 0, max: 1000, decimals: 0 });
    if (!probation.ok || !maxAbsent.ok || !minPresent.ok) return;

    try {
      await updateWorkWeek.mutateAsync({
        weekend_days: weekendDays,
        probation_months: probation.value,
        max_team_absent_pct: maxAbsent.normalized,
        min_team_present: minPresent.value,
        backup_approver_user_id: values.backup_approver_user_id || null,
        check_in_enabled: checkInEnabled,
      });
      setLocalSuccess("Saved work-week, probation, team coverage, and check-in rules.");
      pushToast({
        variant: "success",
        title: "Work-Week Rules Saved",
        description: "Updated weekend schedule, probation, team coverage & check-in toggle.",
      });
    } catch (err: unknown) {
      const mapped = mapErrorToForm(err, WORK_WEEK_FIELDS, "Failed to save work-week rules.");
      for (const [field, msg] of Object.entries(mapped.fieldErrors)) {
        workWeekForm.setError(field as keyof WorkWeekFormValues, { message: msg });
      }
      setWwServerErrors(mapped.formErrors);
      setWwSubmitAttempt((c) => c + 1);
      const msg = err instanceof Error ? err.message : "Failed to save work-week rules.";
      pushToast({ variant: "error", title: "Save Failed", description: msg });
    }
  };

  const handleWorkWeekInvalid = (_errors: FieldErrors<WorkWeekFormValues>) => {
    setWwSubmitAttempt((c) => c + 1);
  };

  const handleQuickUpdateAllowance = async (lt: LeaveTypeResponse, nextDays: number) => {
    if (!canManage || updateLeaveType.isPending || isOffline) return;
    setLocalError(null);
    try {
      await updateLeaveType.mutateAsync({
        leaveTypeId: lt.id,
        payload: { annual_allowance_days: nextDays, confirm_zero_allowance: false },
      });
      setLocalSuccess(`Updated '${lt.name}' allowance to ${nextDays} day(s).`);
    } catch (err: unknown) {
      if (isAbortError(err)) return;
      const msg = formatApiErrorMessage(err, "Failed to update leave type.");
      setLocalError(msg);
    }
  };

  const handleAddLeaveType = async (values: AddLeaveTypeFormValues) => {
    if (!canManage || createLeaveType.isPending || isOffline) return;
    setLocalError(null);
    setLocalSuccess(null);
    setLtServerErrors([]);

    const days = parseDecimal(values.annual_allowance_days, {
      min: 0,
      max: 365,
      decimals: 2,
      label: "Annual Days",
    });
    const carry = parseDecimal(values.carry_forward_cap_days, {
      min: 0,
      max: 365,
      decimals: 2,
      label: "Carry-forward cap days",
    });
    if (!days.ok || !carry.ok) return;

    try {
      const created = await createLeaveType.mutateAsync({
        code: values.code.toLowerCase(),
        name: values.name,
        annual_allowance_days: days.value,
        accrual_mode: values.accrual_mode,
        carry_forward_cap_days: carry.value,
        min_notice_days: 0,
        allow_during_probation: false,
        allow_half_day: true,
        is_paid: values.is_paid,
        is_active: true,
        confirm_zero_allowance: values.is_paid && days.value === 0 && values.confirm_zero_allowance,
      });
      leaveTypeForm.reset({
        code: "",
        name: "",
        annual_allowance_days: "10",
        accrual_mode: "upfront",
        carry_forward_cap_days: "0",
        is_paid: true,
        confirm_zero_allowance: false,
      });
      setLocalSuccess(`Created leave type '${created.name}'.`);
    } catch (err: unknown) {
      if (isAbortError(err)) return;
      const mapped = mapErrorToForm(err, LEAVE_TYPE_FIELDS, "Failed to create leave type.");
      for (const [field, msg] of Object.entries(mapped.fieldErrors)) {
        leaveTypeForm.setError(field as keyof AddLeaveTypeFormValues, { message: msg });
      }
      const desc = describeApiError(err, "Failed to create leave type.");
      const formatted = desc.action ? `${desc.message} ${desc.action}` : desc.message;
      setLtServerErrors(
        desc.code === "ZERO_ALLOWANCE_NOT_CONFIRMED" ? [formatted] : mapped.formErrors
      );
      setLtSubmitAttempt((c) => c + 1);
    }
  };

  const handleLeaveTypeInvalid = (_errors: FieldErrors<AddLeaveTypeFormValues>) => {
    setLtSubmitAttempt((c) => c + 1);
  };

  const handleDeleteLeaveType = async (lt: LeaveTypeResponse) => {
    if (!canManage || deleteLeaveType.isPending || isOffline) return;
    setLocalError(null);
    try {
      await deleteLeaveType.mutateAsync(lt.id);
      setLocalSuccess(`Removed/deactivated leave type '${lt.name}'.`);
    } catch (err: unknown) {
      setLocalError(err instanceof Error ? err.message : "Failed to delete leave type.");
    }
  };

  const handleHolidayYearChange = (raw: string) => {
    setHolidayYearInput(raw);
    const parsed = parseDecimal(raw, { min: 2020, max: 2050, decimals: 0, label: "Year" });
    if (!parsed.ok) {
      setHolidayYearError(parsed.message);
      return;
    }
    setHolidayYearError(null);
    setHolidayYear(parsed.value);
  };

  const handleAddHoliday = async (values: AddHolidayFormValues) => {
    if (!canManage || createHoliday.isPending || isOffline) return;
    setLocalError(null);
    setLocalSuccess(null);
    setHolServerErrors([]);
    try {
      const created = await createHoliday.mutateAsync({
        holiday_date: values.holiday_date,
        name: values.name,
        is_optional: values.is_optional,
        source: "custom",
      });
      holidayForm.reset({ holiday_date: "", name: "", is_optional: false });
      setLocalSuccess(`Added holiday '${created.name}' (${created.holiday_date}).`);
    } catch (err: unknown) {
      const mapped = mapErrorToForm(err, HOLIDAY_FIELDS, "Failed to add holiday.");
      for (const [field, msg] of Object.entries(mapped.fieldErrors)) {
        holidayForm.setError(field as keyof AddHolidayFormValues, { message: msg });
      }
      setHolServerErrors(mapped.formErrors);
      setHolSubmitAttempt((c) => c + 1);
    }
  };

  const handleHolidayInvalid = (_errors: FieldErrors<AddHolidayFormValues>) => {
    setHolSubmitAttempt((c) => c + 1);
  };

  const handleSaveHolidayEdit = async (holidayId: string) => {
    if (!canManage || updateHoliday.isPending || isOffline) return;
    const trimmed = editHolidayName.trim();
    if (!trimmed) {
      setEditHolidayError("Holiday name is required.");
      return;
    }
    if (countCodePoints(trimmed) > MAX_HOLIDAY_NAME_CHARS) {
      setEditHolidayError(`Holiday name must be at most ${MAX_HOLIDAY_NAME_CHARS} characters.`);
      return;
    }
    setLocalError(null);
    setEditHolidayError(null);
    try {
      await updateHoliday.mutateAsync({
        holidayId,
        payload: { name: trimmed },
      });
      setEditingHolidayId(null);
      setLocalSuccess("Holiday updated.");
    } catch (err: unknown) {
      setEditHolidayError(err instanceof Error ? err.message : "Failed to update holiday.");
    }
  };

  const handleDeleteHoliday = async (holidayId: string, name: string) => {
    if (!canManage || deleteHoliday.isPending || isOffline) return;
    setLocalError(null);
    try {
      await deleteHoliday.mutateAsync(holidayId);
      setLocalSuccess(`Deleted holiday '${name}'.`);
    } catch (err: unknown) {
      setLocalError(err instanceof Error ? err.message : "Failed to delete holiday.");
    }
  };

  return (
    <div className="space-y-6">
      {(localError || wwError) && (
        <div
          role="alert"
          className="flex items-center justify-between gap-2 rounded-medium border border-destructive/30 bg-destructive/10 px-4 py-3 text-xs text-destructive"
        >
          <div className="flex items-center gap-2">
            <XCircle className="h-4 w-4 text-destructive shrink-0" aria-hidden="true" />
            <span className="font-medium">{localError || wwError?.message}</span>
          </div>
          {localError && (
            <button
              type="button"
              onClick={() => setLocalError(null)}
              className="font-bold text-destructive hover:text-destructive px-1"
              aria-label="Dismiss config error"
            >
              &times;
            </button>
          )}
        </div>
      )}

      {localSuccess && (
        <div
          role="status"
          aria-live="polite"
          className="flex items-center gap-2 rounded-medium border border-success/30 bg-success/10 px-4 py-3 text-xs font-medium text-success"
        >
          <CheckCircle2 className="h-4 w-4 text-success shrink-0" aria-hidden="true" />
          <span>{localSuccess}</span>
        </div>
      )}

      {/* 1. Work-Week, Probation, Coverage & Check-In Rules */}
      <Card className="border border-border bg-card shadow-sm">
        <CardHeader>
          <div className="flex items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <CalendarClock className="h-4 w-4 text-primary" aria-hidden="true" />
              <CardTitle className="text-base text-foreground">
                Work-Week, Probation &amp; Attendance Rules
              </CardTitle>
            </div>
            <Badge variant="success">
              {mode === "wizard" ? "Stage 6 — Live" : "Postgres Authoritative"}
            </Badge>
          </div>
          <CardDescription className="text-xs text-muted-foreground">
            Configure Weekend Schedule, employee self check-in toggle, probation window, team
            coverage guardrails, and escalation backup approver.
          </CardDescription>
        </CardHeader>
        <CardContent className="text-xs">
          <Form {...workWeekForm}>
            <form
              noValidate
              data-work-week-form="true"
              onSubmit={workWeekForm.handleSubmit(handleSaveWorkWeek, handleWorkWeekInvalid)}
              className="space-y-4"
            >
              <ErrorSummary items={wwSummaryItems} submitAttempt={wwSubmitAttempt} />

              <fieldset className="space-y-1.5">
                <legend className="font-semibold text-foreground">Weekend Schedule</legend>
                <div className="flex flex-wrap gap-1.5">
                  {WEEKDAYS.map((day) => {
                    const active = weekendDays.includes(day);
                    return (
                      <button
                        key={day}
                        type="button"
                        aria-pressed={active}
                        disabled={!canManage}
                        onClick={() => toggleWeekendDay(day)}
                        className={`rounded-small border px-2.5 py-1 text-[11px] font-semibold transition-colors ${
                          active
                            ? "border-primary bg-primary text-primary-foreground"
                            : "border-border bg-background text-foreground hover:border-primary"
                        } disabled:opacity-60`}
                      >
                        {day}
                      </button>
                    );
                  })}
                </div>
              </fieldset>

              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
                <FormField
                  control={workWeekForm.control}
                  name="probation_months"
                  render={({ field }) => (
                    <FormItem>
                      <FormLabel required>Probation (Months)</FormLabel>
                      <FormControl>
                        <Input
                          {...field}
                          type="text"
                          inputMode="numeric"
                          required
                          disabled={!canManage}
                          className="h-8 bg-card text-xs"
                        />
                      </FormControl>
                      <FormMessage />
                    </FormItem>
                  )}
                />

                <FormField
                  control={workWeekForm.control}
                  name="max_team_absent_pct"
                  render={({ field }) => (
                    <FormItem>
                      <FormLabel required>Max Team Absent (%)</FormLabel>
                      <FormControl>
                        <Input
                          {...field}
                          type="text"
                          inputMode="decimal"
                          required
                          disabled={!canManage}
                          className="h-8 bg-card text-xs"
                        />
                      </FormControl>
                      <FormMessage />
                    </FormItem>
                  )}
                />

                <FormField
                  control={workWeekForm.control}
                  name="min_team_present"
                  render={({ field }) => (
                    <FormItem>
                      <FormLabel required>Min Team Present</FormLabel>
                      <FormControl>
                        <Input
                          {...field}
                          type="text"
                          inputMode="numeric"
                          required
                          disabled={!canManage}
                          className="h-8 bg-card text-xs"
                        />
                      </FormControl>
                      <FormMessage />
                    </FormItem>
                  )}
                />

                <FormField
                  control={workWeekForm.control}
                  name="backup_approver_user_id"
                  render={({ field }) => (
                    <FormItem>
                      <FormLabel>Backup Approver</FormLabel>
                      <FormControl>
                        <Select {...field} disabled={!canManage} className="h-8 bg-card text-xs">
                          <option value="">Auto (HR Head / Owner)</option>
                          {backupCandidates.map((emp) => (
                            <option key={emp.id} value={emp.user_id || ""}>
                              {emp.full_name} ({emp.job_title})
                            </option>
                          ))}
                        </Select>
                      </FormControl>
                      <FormMessage />
                    </FormItem>
                  )}
                />
              </div>

              <div className="flex flex-wrap items-center justify-between gap-3 rounded-small border border-border bg-background px-3 py-2.5">
                <div>
                  <span className="font-semibold text-foreground block">
                    Employee Self Check-In Enabled
                  </span>
                  <span className="text-[11px] text-muted-foreground">
                    Allows employees to mark daily `PRESENT` attendance via `/attendance` check-in
                    button.
                  </span>
                </div>
                <button
                  type="button"
                  role="switch"
                  aria-checked={checkInEnabled}
                  aria-label="Toggle Employee Self Check-In"
                  disabled={!canManage}
                  onClick={() => setCheckInEnabled((prev) => !prev)}
                  className={`rounded-full px-3 py-1 text-[11px] font-bold transition-colors ${
                    checkInEnabled
                      ? "bg-success text-success-foreground"
                      : "bg-secondary text-muted-foreground"
                  } disabled:opacity-60`}
                >
                  {checkInEnabled ? "Enabled" : "Disabled"}
                </button>
              </div>

              {canManage && (
                <Button
                  type="submit"
                  size="sm"
                  disabled={updateWorkWeek.isPending || isOffline}
                  className="bg-primary text-primary-foreground hover:bg-primary-hover inline-flex items-center gap-1.5"
                >
                  <Save className="h-3.5 w-3.5" aria-hidden="true" />
                  {updateWorkWeek.isPending ? "Saving Rules..." : "Save Work-Week Rules"}
                </Button>
              )}
            </form>
          </Form>
        </CardContent>
      </Card>

      {/* 2. Leave Types Configuration */}
      <Card className="border border-border bg-card shadow-sm">
        <CardHeader>
          <CardTitle className="text-base text-foreground">Leave Types &amp; Allowances</CardTitle>
          <CardDescription className="text-xs text-muted-foreground">
            Configure annual quotas, upfront/monthly accrual mode, carry-forward caps, notice days,
            probation rules, and half-day support.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-4 text-xs">
          <div className="overflow-x-auto rounded-medium border border-border">
            <table className="w-full min-w-[640px] border-collapse text-left text-xs">
              <thead className="bg-background text-[11px] uppercase text-muted-foreground">
                <tr>
                  <th scope="col" className="border-b border-border px-3 py-2">
                    Leave Type
                  </th>
                  <th scope="col" className="border-b border-border px-3 py-2">
                    Allowance
                  </th>
                  <th scope="col" className="border-b border-border px-3 py-2">
                    Accrual
                  </th>
                  <th scope="col" className="border-b border-border px-3 py-2">
                    Carry Fwd Cap
                  </th>
                  <th scope="col" className="border-b border-border px-3 py-2">
                    Rules
                  </th>
                  {canManage && (
                    <th scope="col" className="border-b border-border px-3 py-2 text-right">
                      Actions
                    </th>
                  )}
                </tr>
              </thead>
              <tbody className="divide-y divide-border bg-card">
                {leaveTypes.map((lt) => (
                  <tr key={lt.id} className="hover:bg-muted/60">
                    <th scope="row" className="px-3 py-2.5 font-normal text-left">
                      <span className="font-bold text-foreground block">{lt.name}</span>
                      <span className="font-mono text-[10px] text-muted-foreground">{lt.code}</span>
                    </th>
                    <td className="px-3 py-2.5 whitespace-nowrap font-semibold text-primary">
                      {formatDays(lt.annual_allowance_days)} days
                    </td>
                    <td className="px-3 py-2.5 whitespace-nowrap capitalize">{lt.accrual_mode}</td>
                    <td className="px-3 py-2.5 whitespace-nowrap">
                      {formatDays(lt.carry_forward_cap_days)} days
                    </td>
                    <td className="px-3 py-2.5 text-[11px] text-muted-foreground">
                      Notice: {lt.min_notice_days}d &bull;{" "}
                      {lt.allow_during_probation ? "Probation OK" : "No Probation"} &bull;{" "}
                      {lt.allow_half_day ? "Half-Day OK" : "Full-Day Only"}
                      {lt.requires_document_after_days
                        ? ` • Doc > ${lt.requires_document_after_days}d`
                        : ""}
                    </td>
                    {canManage && (
                      <td className="px-3 py-2.5 text-right whitespace-nowrap space-x-1.5">
                        <Button
                          type="button"
                          size="sm"
                          variant="outline"
                          disabled={updateLeaveType.isPending || isOffline}
                          onClick={() =>
                            void handleQuickUpdateAllowance(
                              lt,
                              toNumericDays(lt.annual_allowance_days) + 1
                            )
                          }
                          aria-label={`+1d increase allowance for ${lt.name}`}
                          className="text-[11px] px-2 py-1 h-auto"
                        >
                          +1d
                        </Button>
                        <Button
                          type="button"
                          size="sm"
                          variant="outline"
                          disabled={deleteLeaveType.isPending || isOffline}
                          onClick={() => void handleDeleteLeaveType(lt)}
                          aria-label={`Delete leave type ${lt.name}`}
                          className="text-destructive border-destructive/30 hover:bg-destructive/10 text-[11px] px-2 py-1 h-auto"
                        >
                          <Trash2 className="h-3 w-3" aria-hidden="true" />
                        </Button>
                      </td>
                    )}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>

          {canManage && (
            <Form {...leaveTypeForm}>
              <form
                noValidate
                data-add-leave-type-form="true"
                onSubmit={leaveTypeForm.handleSubmit(handleAddLeaveType, handleLeaveTypeInvalid)}
                className="space-y-3 rounded-small border border-border bg-background p-3"
              >
                <ErrorSummary items={ltSummaryItems} submitAttempt={ltSubmitAttempt} />

                <div className="grid grid-cols-1 gap-2 sm:grid-cols-6 items-start">
                  <FormField
                    control={leaveTypeForm.control}
                    name="code"
                    render={({ field }) => (
                      <FormItem>
                        <FormLabel required className="text-[11px]">
                          Code
                        </FormLabel>
                        <FormControl>
                          <Input
                            {...field}
                            type="text"
                            required
                            placeholder="bereavement"
                            className="h-8 bg-card text-xs"
                          />
                        </FormControl>
                        <FormMessage />
                      </FormItem>
                    )}
                  />
                  <div className="sm:col-span-2">
                    <FormField
                      control={leaveTypeForm.control}
                      name="name"
                      render={({ field }) => (
                        <FormItem>
                          <FormLabel required className="text-[11px]">
                            Display Name
                          </FormLabel>
                          <FormControl>
                            <Input
                              {...field}
                              type="text"
                              required
                              placeholder="Bereavement Leave"
                              className="h-8 bg-card text-xs"
                            />
                          </FormControl>
                          <FormMessage />
                        </FormItem>
                      )}
                    />
                  </div>
                  <FormField
                    control={leaveTypeForm.control}
                    name="annual_allowance_days"
                    render={({ field }) => (
                      <FormItem>
                        <FormLabel required className="text-[11px]">
                          Annual Days
                        </FormLabel>
                        <FormControl>
                          <Input
                            {...field}
                            type="text"
                            inputMode="decimal"
                            required
                            className="h-8 bg-card text-xs"
                          />
                        </FormControl>
                        <FormMessage />
                      </FormItem>
                    )}
                  />
                  <FormField
                    control={leaveTypeForm.control}
                    name="accrual_mode"
                    render={({ field }) => (
                      <FormItem>
                        <FormLabel className="text-[11px]">Accrual mode</FormLabel>
                        <FormControl>
                          <Select {...field} className="h-8 bg-card text-[11px]">
                            <option value="upfront">Upfront</option>
                            <option value="monthly">Monthly</option>
                          </Select>
                        </FormControl>
                        <FormMessage />
                      </FormItem>
                    )}
                  />
                  <FormField
                    control={leaveTypeForm.control}
                    name="carry_forward_cap_days"
                    render={({ field }) => (
                      <FormItem>
                        <FormLabel className="text-[11px]">Carry-forward cap days</FormLabel>
                        <FormControl>
                          <Input
                            {...field}
                            type="text"
                            inputMode="decimal"
                            className="h-8 bg-card text-[11px]"
                          />
                        </FormControl>
                        <FormMessage />
                      </FormItem>
                    )}
                  />
                </div>

                <div className="flex flex-wrap items-center justify-between gap-3 pt-1">
                  <div className="space-y-2">
                    <FormField
                      control={leaveTypeForm.control}
                      name="is_paid"
                      render={({ field }) => (
                        <FormItem className="space-y-0">
                          <div className="flex items-center gap-2">
                            <FormControl>
                              <Checkbox
                                id={isPaidCheckboxId}
                                checked={field.value}
                                onCheckedChange={(checked) => {
                                  const next = checked === true;
                                  field.onChange(next);
                                  if (!next) {
                                    leaveTypeForm.setValue("confirm_zero_allowance", false);
                                    leaveTypeForm.clearErrors("confirm_zero_allowance");
                                  }
                                }}
                              />
                            </FormControl>
                            <Label
                              htmlFor={isPaidCheckboxId}
                              className="cursor-pointer text-[11px] font-semibold text-foreground"
                            >
                              Paid leave type
                            </Label>
                          </div>
                        </FormItem>
                      )}
                    />

                    {requiresZeroConfirm && (
                      <FormField
                        control={leaveTypeForm.control}
                        name="confirm_zero_allowance"
                        render={({ field }) => (
                          <FormItem className="rounded-small border border-warning/40 bg-warning/10 p-2.5">
                            <div className="flex items-center gap-2">
                              <FormControl>
                                <Checkbox
                                  id={confirmZeroCheckboxId}
                                  checked={field.value}
                                  onCheckedChange={(checked) => field.onChange(checked === true)}
                                />
                              </FormControl>
                              <Label
                                htmlFor={confirmZeroCheckboxId}
                                required
                                className="cursor-pointer text-[11px] font-semibold text-foreground"
                              >
                                This leave type intentionally has no annual allowance
                              </Label>
                            </div>
                            <FormMessage />
                          </FormItem>
                        )}
                      />
                    )}
                  </div>

                  <Button
                    type="submit"
                    size="sm"
                    disabled={createLeaveType.isPending || isOffline}
                    className="bg-sidebar text-sidebar-foreground hover:bg-primary hover:text-primary-foreground inline-flex items-center gap-1"
                  >
                    <Plus className="h-3.5 w-3.5" aria-hidden="true" />
                    Add Type
                  </Button>
                </div>
              </form>
            </Form>
          )}
        </CardContent>
      </Card>

      {/* 3. Public Holidays Table */}
      <Card className="border border-border bg-card shadow-sm">
        <CardHeader>
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <CardTitle className="text-base text-foreground">
                Public Holidays Calendar ({holidays.length})
              </CardTitle>
              <CardDescription className="text-xs text-muted-foreground">
                Pakistan gazetted holidays are seeded automatically; customize dates per tenant.
              </CardDescription>
            </div>
            <Field className="w-28 gap-1">
              <div className="flex items-center gap-2 text-xs">
                <FieldLabel className="font-semibold text-foreground shrink-0">Year:</FieldLabel>
                <FieldControl>
                  <Input
                    type="text"
                    inputMode="numeric"
                    value={holidayYearInput}
                    onChange={(e) => handleHolidayYearChange(e.target.value)}
                    className="h-8 bg-background px-2 py-1 text-xs text-foreground"
                  />
                </FieldControl>
              </div>
              <FieldError>{holidayYearError}</FieldError>
            </Field>
          </div>
        </CardHeader>
        <CardContent className="space-y-4 text-xs">
          {canManage && (
            <Form {...holidayForm}>
              <form
                noValidate
                data-add-holiday-form="true"
                onSubmit={holidayForm.handleSubmit(handleAddHoliday, handleHolidayInvalid)}
                className="space-y-3 rounded-small border border-border bg-background p-3"
              >
                <ErrorSummary items={holSummaryItems} submitAttempt={holSubmitAttempt} />

                <div className="grid grid-cols-1 gap-2 sm:grid-cols-5 items-end">
                  <FormField
                    control={holidayForm.control}
                    name="holiday_date"
                    render={({ field }) => (
                      <FormItem>
                        <FormLabel required className="text-[11px]">
                          Holiday Date
                        </FormLabel>
                        <FormControl>
                          <Input {...field} type="date" required className="h-8 bg-card text-xs" />
                        </FormControl>
                        <FormMessage />
                      </FormItem>
                    )}
                  />
                  <div className="sm:col-span-2">
                    <FormField
                      control={holidayForm.control}
                      name="name"
                      render={({ field }) => (
                        <FormItem>
                          <FormLabel required className="text-[11px]">
                            Holiday Name
                          </FormLabel>
                          <FormControl>
                            <Input
                              {...field}
                              type="text"
                              required
                              placeholder="e.g. Company Foundation Day"
                              className="h-8 bg-card text-xs"
                            />
                          </FormControl>
                          <FormMessage />
                        </FormItem>
                      )}
                    />
                  </div>
                  <FormField
                    control={holidayForm.control}
                    name="is_optional"
                    render={({ field }) => (
                      <FormItem className="pb-2">
                        <div className="flex items-center gap-2">
                          <FormControl>
                            <Checkbox
                              id={optionalHolidayCheckboxId}
                              checked={field.value}
                              onCheckedChange={(checked) => field.onChange(checked === true)}
                            />
                          </FormControl>
                          <Label
                            htmlFor={optionalHolidayCheckboxId}
                            className="cursor-pointer text-[11px] font-semibold text-foreground"
                          >
                            Optional Holiday
                          </Label>
                        </div>
                      </FormItem>
                    )}
                  />
                  <Button
                    type="submit"
                    size="sm"
                    disabled={createHoliday.isPending || isOffline}
                    className="bg-sidebar text-sidebar-foreground hover:bg-primary hover:text-primary-foreground inline-flex items-center gap-1"
                  >
                    <Plus className="h-3.5 w-3.5" aria-hidden="true" />
                    Add Holiday
                  </Button>
                </div>
              </form>
            </Form>
          )}

          <div className="overflow-x-auto rounded-medium border border-border">
            <table className="w-full border-collapse text-left text-xs">
              <thead className="bg-background text-[11px] uppercase text-muted-foreground">
                <tr>
                  <th scope="col" className="border-b border-border px-3 py-2">
                    Date
                  </th>
                  <th scope="col" className="border-b border-border px-3 py-2">
                    Holiday
                  </th>
                  <th scope="col" className="border-b border-border px-3 py-2">
                    Type
                  </th>
                  {canManage && (
                    <th scope="col" className="border-b border-border px-3 py-2 text-right">
                      Actions
                    </th>
                  )}
                </tr>
              </thead>
              <tbody className="divide-y divide-border bg-card">
                {holidays.length === 0 ? (
                  <tr>
                    <td
                      colSpan={canManage ? 4 : 3}
                      className="px-3 py-4 text-center text-muted-foreground"
                    >
                      No holidays found for {holidayYear}.
                    </td>
                  </tr>
                ) : (
                  holidays.map((hol) => (
                    <tr key={hol.id} className="hover:bg-muted/60">
                      <td className="px-3 py-2 font-mono whitespace-nowrap text-foreground">
                        {hol.holiday_date}
                      </td>
                      <th scope="row" className="px-3 py-2 font-semibold text-foreground text-left">
                        {editingHolidayId === hol.id ? (
                          <form
                            noValidate
                            onSubmit={(e) => {
                              e.preventDefault();
                              void handleSaveHolidayEdit(hol.id);
                            }}
                            className="flex items-start gap-1.5"
                          >
                            <Field className="gap-1">
                              <FieldLabel className="sr-only">
                                {`Edit holiday name for ${hol.holiday_date}`}
                              </FieldLabel>
                              <FieldControl>
                                <Input
                                  type="text"
                                  value={editHolidayName}
                                  onChange={(e) => {
                                    setEditHolidayName(e.target.value);
                                    setEditHolidayError(null);
                                  }}
                                  className="h-7 px-2 py-1 text-xs"
                                />
                              </FieldControl>
                              <FieldError announce="assertive">{editHolidayError}</FieldError>
                            </Field>
                            <Button
                              type="submit"
                              size="sm"
                              className="bg-primary text-primary-foreground text-[11px] px-2 py-1 h-7"
                            >
                              Save
                            </Button>
                          </form>
                        ) : (
                          hol.name
                        )}
                      </th>
                      <td className="px-3 py-2 whitespace-nowrap">
                        <Badge
                          variant={hol.is_optional ? "outline" : "primary"}
                          className="text-[10px]"
                        >
                          {hol.is_optional ? "Optional" : "Gazetted"}
                        </Badge>
                      </td>
                      {canManage && (
                        <td className="px-3 py-2 text-right whitespace-nowrap space-x-1.5">
                          <Button
                            type="button"
                            size="sm"
                            variant="outline"
                            onClick={() => {
                              setEditingHolidayId(hol.id);
                              setEditHolidayName(hol.name);
                              setEditHolidayError(null);
                            }}
                            className="text-[11px] px-2 py-1 h-auto"
                          >
                            Edit
                          </Button>
                          <Button
                            type="button"
                            size="sm"
                            variant="outline"
                            disabled={deleteHoliday.isPending || isOffline}
                            onClick={() => void handleDeleteHoliday(hol.id, hol.name)}
                            aria-label={`Delete holiday ${hol.name}`}
                            className="text-destructive border-destructive/30 hover:bg-destructive/10 text-[11px] px-2 py-1 h-auto"
                          >
                            <Trash2 className="h-3 w-3" aria-hidden="true" />
                          </Button>
                        </td>
                      )}
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>
        </CardContent>
      </Card>
    </div>
  );
}
