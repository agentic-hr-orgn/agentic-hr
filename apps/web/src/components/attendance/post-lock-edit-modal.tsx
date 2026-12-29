"use client";

import React, { useMemo, useRef, useState } from "react";
import { Lock, Send } from "lucide-react";
import { useForm, useWatch, type FieldErrors } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { z } from "@/lib/zod";
import {
  ATTENDANCE_STATUSES,
  ATTENDANCE_STATUS_LABELS,
  type AttendanceStatusOption,
} from "@/components/attendance/attendance-status-badges";
import { Button } from "@/components/ui/button";
import { CharacterCounter } from "@/components/ui/character-counter";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { ErrorSummary, type ErrorSummaryItem } from "@/components/ui/error-summary";
import {
  Form,
  FormControl,
  FormField,
  FormItem,
  FormLabel,
  FormMessage,
} from "@/components/ui/form";
import { Input } from "@/components/ui/input";
import { Select } from "@/components/ui/select";
import { Textarea } from "@/components/ui/textarea";
import { useRequestPostLockEdit } from "@/hooks/use-attendance";
import { describeApiError } from "@/lib/api-errors";
import { isAbortError } from "@/lib/api-request";
import { mapErrorToForm, useReturnFocus } from "@/lib/form-utils";
import {
  MAX_ATTENDANCE_NOTES_CHARS,
  MAX_POST_LOCK_REASON_CHARS,
  MIN_POST_LOCK_REASON_CHARS,
  countCodePoints,
} from "@/lib/limits";
import { useToastStore } from "@/stores/toast-store";

export interface PostLockEmployeeOption {
  employee_id: string;
  employee_name: string;
  employee_email: string;
}

interface PostLockEditModalProps {
  yearMonth: string;
  monthStart: string;
  monthEnd: string;
  employees: PostLockEmployeeOption[];
  defaultEmployeeId?: string;
  defaultDate?: string;
  isOffline: boolean;
  onClose: () => void;
}

function buildPostLockSchema(monthStart: string, monthEnd: string) {
  return z.object({
    employee_id: z.string().min(1, "Select an employee."),
    attendance_date: z
      .string()
      .regex(/^\d{4}-\d{2}-\d{2}$/, "Attendance date is required.")
      .refine(
        (d) => d >= monthStart && d <= monthEnd,
        `Attendance date must be between ${monthStart} and ${monthEnd}.`
      ),
    new_status: z.enum(ATTENDANCE_STATUSES),
    approver_role: z.enum(["hr_head", "owner"]),
    notes: z
      .string()
      .refine(
        (v) => countCodePoints(v) <= MAX_ATTENDANCE_NOTES_CHARS,
        `Notes must be at most ${MAX_ATTENDANCE_NOTES_CHARS} characters.`
      ),
    reason: z
      .string()
      .trim()
      .refine(
        (v) => countCodePoints(v) >= MIN_POST_LOCK_REASON_CHARS,
        `Justification reason must be at least ${MIN_POST_LOCK_REASON_CHARS} characters.`
      )
      .refine(
        (v) => countCodePoints(v) <= MAX_POST_LOCK_REASON_CHARS,
        `Justification reason must be at most ${MAX_POST_LOCK_REASON_CHARS} characters.`
      ),
  });
}

type PostLockFormValues = {
  employee_id: string;
  attendance_date: string;
  new_status: AttendanceStatusOption;
  approver_role: "hr_head" | "owner";
  notes: string;
  reason: string;
};

const FIELD_NAMES: readonly (keyof PostLockFormValues)[] = [
  "employee_id",
  "attendance_date",
  "new_status",
  "approver_role",
  "notes",
  "reason",
];

const FIELD_LABELS: Record<keyof PostLockFormValues, string> = {
  employee_id: "Employee",
  attendance_date: "Attendance Date",
  new_status: "Corrected Status",
  approver_role: "Approver Gate",
  notes: "Updated Notes (Optional)",
  reason: "Justification Reason",
};

export function PostLockEditModal({
  yearMonth,
  monthStart,
  monthEnd,
  employees,
  defaultEmployeeId,
  defaultDate,
  isOffline,
  onClose,
}: PostLockEditModalProps) {
  useReturnFocus(true);

  const requestEdit = useRequestPostLockEdit();
  const pushToast = useToastStore((s) => s.pushToast);
  const firstSelectRef = useRef<HTMLSelectElement | null>(null);
  const [serverErrors, setServerErrors] = useState<string[]>([]);
  const [submitAttempt, setSubmitAttempt] = useState(0);

  const schema = useMemo(() => buildPostLockSchema(monthStart, monthEnd), [monthStart, monthEnd]);

  const form = useForm<PostLockFormValues>({
    resolver: zodResolver(schema),
    shouldFocusError: false,
    defaultValues: {
      employee_id: defaultEmployeeId || employees[0]?.employee_id || "",
      attendance_date: defaultDate || monthStart,
      new_status: "PRESENT",
      approver_role: "hr_head",
      notes: "",
      reason: "",
    },
  });

  const isSubmitting = requestEdit.isPending || form.formState.isSubmitting;
  const notesValue = useWatch({ control: form.control, name: "notes" });
  const reasonValue = useWatch({ control: form.control, name: "reason" });

  const summaryItems: ErrorSummaryItem[] = useMemo(() => {
    const items: ErrorSummaryItem[] = [];
    for (const key of FIELD_NAMES) {
      const err = form.formState.errors[key];
      if (!err?.message) continue;
      const el = document.querySelector<HTMLElement>(`[name="${key}"]`);
      items.push({
        fieldId: el?.id || undefined,
        label: FIELD_LABELS[key],
        message: String(err.message),
      });
    }
    for (const msg of serverErrors) {
      items.push({ message: msg });
    }
    return items;
  }, [form.formState.errors, serverErrors]);

  const handleInvalid = (_errors: FieldErrors<PostLockFormValues>) => {
    setSubmitAttempt((c) => c + 1);
  };

  const handleValidSubmit = async (values: PostLockFormValues) => {
    if (isOffline) return;
    setServerErrors([]);

    try {
      const res = await requestEdit.mutateAsync({
        employee_id: values.employee_id,
        attendance_date: values.attendance_date,
        new_status: values.new_status,
        approver_role: values.approver_role,
        notes: values.notes.trim() || undefined,
        reason: values.reason.trim(),
      });
      pushToast({
        variant: "success",
        title: "Post-Lock Edit Approval Requested",
        description: `Correction for ${res.employee_name} on ${res.attendance_date} (${res.new_status}) awaits ${res.approver_role} approval.`,
        actionLabel: "Open Approvals",
        actionHref: "/approvals",
      });
      onClose();
    } catch (err: unknown) {
      if (isAbortError(err)) return;
      const mapped = mapErrorToForm(err, FIELD_NAMES, "Failed to submit post-lock edit request.");
      for (const [field, message] of Object.entries(mapped.fieldErrors)) {
        if (message) {
          form.setError(field as keyof PostLockFormValues, { message });
        }
      }
      const desc = describeApiError(err, "Failed to submit post-lock edit request.");
      const formatted = desc.action ? `${desc.message} ${desc.action}` : desc.message;
      setServerErrors(mapped.formErrors.length > 0 ? mapped.formErrors : [formatted]);
      setSubmitAttempt((c) => c + 1);
      pushToast({
        variant: "error",
        title: desc.title,
        description: formatted,
      });
    }
  };

  return (
    <Dialog
      open={true}
      onOpenChange={(nextOpen) => {
        if (!nextOpen && !isSubmitting) {
          onClose();
        }
      }}
    >
      <DialogContent
        closeLabel="Close post-lock edit modal"
        closeDisabled={isSubmitting}
        onOpenAutoFocus={(e) => {
          if (firstSelectRef.current) {
            e.preventDefault();
            firstSelectRef.current.focus();
          }
        }}
        onEscapeKeyDown={(e) => {
          if (isSubmitting) e.preventDefault();
        }}
        onInteractOutside={(e) => {
          if (isSubmitting || form.formState.isDirty) e.preventDefault();
        }}
        className="max-w-lg p-0 gap-0"
      >
        <DialogHeader className="border-b border-border bg-background px-5 py-4">
          <div className="flex items-center gap-2">
            <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-small bg-warning/15 text-warning">
              <Lock className="h-4 w-4" aria-hidden="true" />
            </div>
            <div>
              <DialogTitle className="text-base font-bold">
                Request Post-Lock Edit ({yearMonth})
              </DialogTitle>
              <DialogDescription className="text-[11px]">
                Creates a Stage 2 governance approval (`attendance.post_lock_edit`) with audit diff.
              </DialogDescription>
            </div>
          </div>
        </DialogHeader>

        <Form {...form}>
          <form
            noValidate
            onSubmit={form.handleSubmit(handleValidSubmit, handleInvalid)}
            className="space-y-4 p-5 text-xs"
          >
            <ErrorSummary items={summaryItems} submitAttempt={submitAttempt} />

            <FormField
              control={form.control}
              name="employee_id"
              render={({ field }) => (
                <FormItem>
                  <FormLabel required>Employee</FormLabel>
                  <FormControl>
                    <Select
                      {...field}
                      required
                      ref={(el) => {
                        field.ref(el);
                        firstSelectRef.current = el;
                      }}
                    >
                      {employees.map((emp) => (
                        <option key={emp.employee_id} value={emp.employee_id}>
                          {emp.employee_name} ({emp.employee_email})
                        </option>
                      ))}
                    </Select>
                  </FormControl>
                  <FormMessage />
                </FormItem>
              )}
            />

            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              <FormField
                control={form.control}
                name="attendance_date"
                render={({ field }) => (
                  <FormItem>
                    <FormLabel required>Attendance Date</FormLabel>
                    <FormControl>
                      <Input {...field} type="date" min={monthStart} max={monthEnd} required />
                    </FormControl>
                    <FormMessage />
                  </FormItem>
                )}
              />

              <FormField
                control={form.control}
                name="new_status"
                render={({ field }) => (
                  <FormItem>
                    <FormLabel>Corrected Status</FormLabel>
                    <FormControl>
                      <Select {...field}>
                        {ATTENDANCE_STATUSES.map((st) => (
                          <option key={st} value={st}>
                            {ATTENDANCE_STATUS_LABELS[st]} ({st})
                          </option>
                        ))}
                      </Select>
                    </FormControl>
                    <FormMessage />
                  </FormItem>
                )}
              />
            </div>

            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              <FormField
                control={form.control}
                name="approver_role"
                render={({ field }) => (
                  <FormItem>
                    <FormLabel>Approver Gate</FormLabel>
                    <FormControl>
                      <Select {...field}>
                        <option value="hr_head">HR Head Approval</option>
                        <option value="owner">Owner Approval</option>
                      </Select>
                    </FormControl>
                    <FormMessage />
                  </FormItem>
                )}
              />

              <FormField
                control={form.control}
                name="notes"
                render={({ field }) => (
                  <FormItem>
                    <div className="flex items-center justify-between gap-2">
                      <FormLabel>Updated Notes (Optional)</FormLabel>
                      <CharacterCounter
                        current={countCodePoints(notesValue)}
                        max={MAX_ATTENDANCE_NOTES_CHARS}
                      />
                    </div>
                    <FormControl>
                      <Input {...field} type="text" placeholder="e.g. Retroactive correction" />
                    </FormControl>
                    <FormMessage />
                  </FormItem>
                )}
              />
            </div>

            <FormField
              control={form.control}
              name="reason"
              render={({ field }) => (
                <FormItem>
                  <div className="flex items-center justify-between gap-2">
                    <FormLabel required>Justification Reason</FormLabel>
                    <CharacterCounter
                      current={countCodePoints(reasonValue)}
                      max={MAX_POST_LOCK_REASON_CHARS}
                    />
                  </div>
                  <FormControl>
                    <Textarea
                      {...field}
                      dir="auto"
                      rows={3}
                      required
                      placeholder="Explain why a payroll-locked date requires modification..."
                    />
                  </FormControl>
                  <FormMessage />
                </FormItem>
              )}
            />

            <DialogFooter className="border-t border-border pt-3">
              <Button type="button" variant="outline" onClick={onClose} disabled={isSubmitting}>
                Cancel
              </Button>
              <Button
                type="submit"
                disabled={isSubmitting || isOffline}
                className="bg-primary text-primary-foreground hover:bg-primary-hover inline-flex items-center gap-1.5"
              >
                <Send className="h-3.5 w-3.5" aria-hidden="true" />
                {isSubmitting ? "Submitting..." : "Submit Post-Lock Request"}
              </Button>
            </DialogFooter>
          </form>
        </Form>
      </DialogContent>
    </Dialog>
  );
}
