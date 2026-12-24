"use client";

import React, { useEffect, useId, useState } from "react";
import { AlertTriangle, CheckCircle2, Lock, Sparkles } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Field, FieldControl, FieldLabel } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { PostLockEditModal } from "@/components/attendance/post-lock-edit-modal";
import {
  useAutoFillMonthAttendance,
  useLockMonthAttendance,
  useMonthAttendanceReview,
} from "@/hooks/use-attendance";
import { useFormatters } from "@/hooks/use-formatters";
import { describeApiError, formatApiErrorMessage } from "@/lib/api-errors";
import { isAbortError } from "@/lib/api-request";
import { useToastStore } from "@/stores/toast-store";

interface MonthReviewTabProps {
  canManage: boolean;
  isOffline: boolean;
}

export function MonthReviewTab({ canManage, isOffline }: MonthReviewTabProps) {
  const monthInputId = useId();
  const tableCaptionId = useId();

  const { formatDateTime, getTodayDateString } = useFormatters();
  // Deterministic SSR initial month synced after mount to prevent hydration #418
  const [yearMonth, setYearMonth] = useState("2026-11");
  useEffect(() => {
    setYearMonth(getTodayDateString().slice(0, 7));
  }, [getTodayDateString]);

  const [showPostLockModal, setShowPostLockModal] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);

  const {
    data: review,
    isLoading,
    error: reviewError,
  } = useMonthAttendanceReview(yearMonth, canManage && !isOffline);

  const autoFillMutation = useAutoFillMonthAttendance();
  const lockMutation = useLockMonthAttendance();
  const pushToast = useToastStore((s) => s.pushToast);

  const handleAutoFill = async () => {
    if (!canManage || review?.is_locked || autoFillMutation.isPending || isOffline) return;
    setActionError(null);
    try {
      const res = await autoFillMutation.mutateAsync({
        yearMonth,
        payload: { overwrite_existing: false },
      });
      pushToast({
        variant: "success",
        title: `Auto-Filled ${res.year_month}`,
        description: `Filled ${res.total_filled} day(s) (${res.filled_weekend_days} weekends, ${res.filled_holiday_days} holidays, ${res.filled_leave_days} leave days).`,
      });
    } catch (err: unknown) {
      if (isAbortError(err)) return;
      const desc = describeApiError(err, "Auto-fill failed.");
      const msg =
        desc.code === "ATTENDANCE_MONTH_LOCKED"
          ? `${desc.message.includes(yearMonth) ? desc.message : `Attendance for ${yearMonth} is locked for payroll and cannot be edited directly.`} ${desc.action ?? ""}`.trim()
          : formatApiErrorMessage(err, "Auto-fill failed.");
      setActionError(msg);
      pushToast({ variant: "error", title: desc.title, description: msg });
    }
  };

  const handleLockMonth = async () => {
    if (!canManage || !review || review.is_locked || lockMutation.isPending || isOffline) return;
    setActionError(null);
    try {
      const res = await lockMutation.mutateAsync(yearMonth);
      pushToast({
        variant: "success",
        title: `Locked ${res.year_month}`,
        description: `Payroll lock applied across ${res.employee_count} employee(s) and ${res.record_count} record(s).`,
      });
    } catch (err: unknown) {
      if (isAbortError(err)) return;
      const desc = describeApiError(err, "Failed to lock attendance month.");
      const msg =
        desc.code === "ATTENDANCE_MONTH_LOCKED"
          ? `${desc.message.includes(yearMonth) ? desc.message : `Attendance for ${yearMonth} is locked for payroll and cannot be edited directly.`} ${desc.action ?? ""}`.trim()
          : formatApiErrorMessage(err, "Failed to lock attendance month.");
      setActionError(msg);
      pushToast({ variant: "error", title: desc.title, description: msg });
    }
  };

  const totalGaps = review?.total_gaps ?? 0;
  const isLocked = Boolean(review?.is_locked);
  const canLock = Boolean(review?.can_lock) && totalGaps === 0 && !isLocked && !isOffline;

  return (
    <div className="space-y-5">
      <div className="grid grid-cols-1 gap-4 sm:grid-cols-3">
        <Card className="border border-border bg-card shadow-sm">
          <CardContent className="pt-4">
            <span className="text-[11px] font-semibold uppercase text-muted-foreground">
              Active Employees
            </span>
            <p className="mt-1 text-2xl font-extrabold text-foreground">
              {review?.active_employees ?? 0}
            </p>
          </CardContent>
        </Card>
        <Card
          className={`border shadow-sm ${
            totalGaps > 0 ? "border-warning/30 bg-warning/10" : "border-success/30 bg-success/10"
          }`}
        >
          <CardContent className="pt-4">
            <span className="text-[11px] font-semibold uppercase text-muted-foreground">
              Missing Status Gaps
            </span>
            <p
              className={`mt-1 text-2xl font-extrabold ${
                totalGaps > 0 ? "text-warning" : "text-success"
              }`}
            >
              {totalGaps}
            </p>
          </CardContent>
        </Card>
        <Card className="border border-border bg-card shadow-sm">
          <CardContent className="pt-4">
            <span className="text-[11px] font-semibold uppercase text-muted-foreground">
              Payroll Month Status
            </span>
            <div className="mt-2">
              {isLocked ? (
                <Badge variant="warning" className="inline-flex items-center gap-1">
                  <Lock className="h-3 w-3" aria-hidden="true" />
                  Locked
                </Badge>
              ) : (
                <Badge variant="success">Unlocked / Open</Badge>
              )}
            </div>
          </CardContent>
        </Card>
      </div>

      {isLocked && review && (
        <div
          role="status"
          aria-live="polite"
          className="flex flex-wrap items-center justify-between gap-3 rounded-medium border border-warning/30 bg-warning/10 px-4 py-3 text-xs text-warning"
        >
          <div className="flex items-center gap-2">
            <Lock className="h-4 w-4 text-warning shrink-0" aria-hidden="true" />
            <span>
              <strong>{review.year_month} is Locked for Payroll</strong>
              {review.locked_by ? ` (Locked by ${review.locked_by}` : " ("}
              {review.locked_at ? ` at ${formatDateTime(review.locked_at)})` : ")"}. Direct edits
              are blocked.
            </span>
          </div>
          <Button
            type="button"
            size="sm"
            disabled={review.employees.length === 0 || isOffline}
            onClick={() => setShowPostLockModal(true)}
            className="bg-sidebar text-sidebar-foreground hover:bg-primary hover:text-primary-foreground text-xs"
          >
            Request Post-Lock Edit
          </Button>
        </div>
      )}

      {!isLocked && totalGaps > 0 && (
        <div className="flex flex-wrap items-center justify-between gap-3 rounded-medium border border-warning/30 bg-warning/10 px-4 py-3 text-xs text-warning">
          <div className="flex items-center gap-2">
            <AlertTriangle className="h-4 w-4 text-warning shrink-0" aria-hidden="true" />
            <span>
              <strong>Cannot Lock Month:</strong> {totalGaps} attendance gap(s) remain across active
              employees. Run Auto-Fill or fill missing working days first.
            </span>
          </div>
          <Button
            type="button"
            size="sm"
            variant="outline"
            disabled={autoFillMutation.isPending || isOffline}
            onClick={() => void handleAutoFill()}
            className="border-warning/30 bg-card text-warning hover:bg-warning/15 text-xs inline-flex items-center gap-1.5"
          >
            <Sparkles className="h-3.5 w-3.5" aria-hidden="true" />
            {autoFillMutation.isPending
              ? "Auto-Filling..."
              : "Auto-Fill Weekends/Holidays/ON_LEAVE"}
          </Button>
        </div>
      )}

      {(actionError || reviewError) && (
        <div
          role="alert"
          className="rounded-medium border border-destructive/30 bg-destructive/10 px-4 py-3 text-xs font-medium text-destructive"
        >
          {actionError || reviewError?.message}
        </div>
      )}

      <Card className="border border-border bg-card shadow-sm">
        <CardHeader>
          <div className="flex flex-wrap items-end justify-between gap-3">
            <div>
              <CardTitle className="text-base text-foreground">
                Month Completeness Review &amp; Lock ({yearMonth})
              </CardTitle>
              <CardDescription className="text-xs text-muted-foreground">
                Verify every active employee has an attendance status on every calendar day prior to
                locking payroll.
              </CardDescription>
            </div>

            <div className="flex flex-wrap items-end gap-3">
              <div role="search" aria-label="Select month for review">
                <Field controlId={monthInputId} className="gap-1">
                  <FieldLabel className="text-[11px] font-semibold text-foreground">
                    Review Month
                  </FieldLabel>
                  <FieldControl>
                    <Input
                      type="month"
                      value={yearMonth}
                      onChange={(e) => {
                        setActionError(null);
                        setYearMonth(e.target.value);
                      }}
                      className="h-8 bg-background px-2.5 py-1.5 text-xs text-foreground"
                    />
                  </FieldControl>
                </Field>
              </div>

              {!isLocked && (
                <Button
                  type="button"
                  size="sm"
                  disabled={!canLock || lockMutation.isPending}
                  onClick={() => void handleLockMonth()}
                  className="bg-sidebar text-sidebar-foreground hover:bg-primary hover:text-primary-foreground text-xs inline-flex items-center gap-1.5"
                >
                  <CheckCircle2 className="h-3.5 w-3.5" aria-hidden="true" />
                  {lockMutation.isPending ? "Locking Month..." : "Lock Month"}
                </Button>
              )}
            </div>
          </div>
        </CardHeader>

        <CardContent>
          {isLoading ? (
            <p className="py-8 text-center text-xs text-muted-foreground">
              Computing month attendance review...
            </p>
          ) : !review || review.employees.length === 0 ? (
            <div className="rounded-medium border border-dashed border-border bg-background px-4 py-8 text-center text-xs text-muted-foreground">
              No active employees eligible for {yearMonth}.
            </div>
          ) : (
            <div
              tabIndex={0}
              role="region"
              aria-labelledby={tableCaptionId}
              className="overflow-auto rounded-medium border border-border"
            >
              <table className="w-full min-w-[780px] border-separate border-spacing-0 text-left text-xs">
                <caption id={tableCaptionId} className="sr-only">
                  Monthly attendance review and missing dates for {yearMonth}
                </caption>
                <thead className="bg-background text-[11px] uppercase tracking-wide text-muted-foreground">
                  <tr>
                    <th scope="col" className="border-b border-border px-3.5 py-2.5 font-semibold">
                      Employee
                    </th>
                    <th scope="col" className="border-b border-border px-3 py-2.5 font-semibold">
                      Summary
                    </th>
                    <th scope="col" className="border-b border-border px-3 py-2.5 font-semibold">
                      Recorded
                    </th>
                    <th scope="col" className="border-b border-border px-3.5 py-2.5 font-semibold">
                      Days With No Status (Gaps)
                    </th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-border bg-card">
                  {review.employees.map((emp) => (
                    <tr key={emp.employee_id} className="hover:bg-muted/60 align-top">
                      <th scope="row" className="px-3.5 py-2.5 font-normal text-left">
                        <span className="font-bold text-foreground block">{emp.employee_name}</span>
                        <span className="text-[11px] text-muted-foreground">
                          {emp.department_name || emp.employee_email}
                        </span>
                      </th>
                      <td className="px-3 py-2.5 whitespace-nowrap text-[11px] text-muted-foreground">
                        P:{emp.present_days} &bull; WFH:{emp.wfh_days} &bull; L:{emp.on_leave_days}{" "}
                        &bull; H:{emp.holiday_days} &bull; W:{emp.weekend_days}
                      </td>
                      <td className="px-3 py-2.5 whitespace-nowrap font-semibold text-foreground">
                        {emp.recorded_days} / {review.days_in_month}
                      </td>
                      <td className="px-3.5 py-2.5">
                        {(emp.missing_days ?? []).length === 0 ? (
                          <Badge variant="success" className="text-[10px]">
                            0 Gaps
                          </Badge>
                        ) : (
                          <div className="flex flex-wrap gap-1">
                            {(emp.missing_days ?? []).map((d) => (
                              <span
                                key={d}
                                className="inline-flex items-center rounded border border-destructive/30 bg-destructive/10 px-1.5 py-0.5 font-mono text-[10px] font-semibold text-destructive"
                              >
                                {d}
                              </span>
                            ))}
                          </div>
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </CardContent>
      </Card>

      {showPostLockModal && review && (
        <PostLockEditModal
          yearMonth={review.year_month}
          monthStart={review.month_start}
          monthEnd={review.month_end}
          employees={review.employees.map((e) => ({
            employee_id: e.employee_id,
            employee_name: e.employee_name,
            employee_email: e.employee_email,
          }))}
          isOffline={isOffline}
          onClose={() => setShowPostLockModal(false)}
        />
      )}
    </div>
  );
}
