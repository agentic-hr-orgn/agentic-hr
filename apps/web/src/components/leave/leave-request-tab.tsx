"use client";

import React, { useId, useMemo, useState } from "react";
import { useForm, useWatch, type FieldErrors } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { z } from "@/lib/zod";
import {
  AlertTriangle,
  Bot,
  CalendarPlus,
  CheckCircle2,
  ClipboardList,
  Send,
  ShieldAlert,
  Sparkles,
} from "lucide-react";
import type { LeaveIntakeResponse, LeaveTypeResponse } from "@agentic-hr/contracts";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { CharacterCounter } from "@/components/ui/character-counter";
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
import { Textarea } from "@/components/ui/textarea";
import { PolicyCheckBadge, formatDays } from "@/components/leave/leave-status-badges";
import { useLeaveIntake, useSubmitLeaveRequest } from "@/hooks/use-leave";
import { describeApiError, formatApiErrorMessage } from "@/lib/api-errors";
import { isAbortError } from "@/lib/api-request";
import { mapErrorToForm } from "@/lib/form-utils";
import {
  countCodePoints,
  MAX_LEAVE_INTAKE_MESSAGE_CHARS,
  MAX_LEAVE_REASON_CHARS,
  MIN_LEAVE_REASON_CHARS,
} from "@/lib/limits";
import { useToastStore } from "@/stores/toast-store";

interface LeaveRequestTabProps {
  leaveTypes: LeaveTypeResponse[];
  isOffline: boolean;
  onSubmitted?: () => void;
}

type RequestMode = "assistant" | "form";

const leaveRequestSchema = z
  .object({
    leave_type_code: z.string().min(1, "Select a leave type."),
    is_half_day: z.boolean(),
    start_date: z.string().regex(/^\d{4}-\d{2}-\d{2}$/, "Start date is required."),
    end_date: z.string(),
    half_day_period: z.enum(["morning", "afternoon"]),
    document_id: z.string().trim(),
    reason: z
      .string()
      .trim()
      .refine(
        (v) => countCodePoints(v) >= MIN_LEAVE_REASON_CHARS,
        `Reason must be at least ${MIN_LEAVE_REASON_CHARS} characters.`
      )
      .refine(
        (v) => countCodePoints(v) <= MAX_LEAVE_REASON_CHARS,
        `Reason must be at most ${MAX_LEAVE_REASON_CHARS.toLocaleString("en-US")} characters.`
      ),
  })
  .superRefine((vals, ctx) => {
    if (!vals.is_half_day) {
      if (!/^\d{4}-\d{2}-\d{2}$/.test(vals.end_date)) {
        ctx.addIssue({
          code: "custom",
          path: ["end_date"],
          message: "End date is required.",
        });
      } else if (vals.start_date && vals.end_date < vals.start_date) {
        ctx.addIssue({
          code: "custom",
          path: ["end_date"],
          message: "End date cannot be earlier than start date.",
        });
      }
    }
  });

type LeaveRequestFormValues = z.infer<typeof leaveRequestSchema>;

const LEAVE_REQUEST_FIELDS: readonly (keyof LeaveRequestFormValues)[] = [
  "leave_type_code",
  "start_date",
  "end_date",
  "is_half_day",
  "half_day_period",
  "document_id",
  "reason",
];

const LEAVE_REQUEST_LABELS: Record<keyof LeaveRequestFormValues, string> = {
  leave_type_code: "Leave Type",
  start_date: "Start Date",
  end_date: "End Date",
  is_half_day: "Half-Day Leave",
  half_day_period: "Half-Day Period",
  document_id: "Supporting Document ID",
  reason: "Reason",
};

export function LeaveRequestTab({ leaveTypes, isOffline, onSubmitted }: LeaveRequestTabProps) {
  const halfDayId = useId();
  const [mode, setMode] = useState<RequestMode>("assistant");
  const [actionError, setActionError] = useState<string | null>(null);

  // AI Leave Intake state
  const [chatInput, setChatInput] = useState("");
  const [intakeError, setIntakeError] = useState<string | null>(null);
  const [conversationContext, setConversationContext] = useState<Record<string, unknown> | null>(
    null
  );
  const [intakeResult, setIntakeResult] = useState<LeaveIntakeResponse | null>(null);

  const [formServerErrors, setFormServerErrors] = useState<string[]>([]);
  const [formSubmitAttempt, setFormSubmitAttempt] = useState(0);

  const intakeMutation = useLeaveIntake();
  const submitMutation = useSubmitLeaveRequest();
  const pushToast = useToastStore((s) => s.pushToast);

  const activeLeaveTypes = leaveTypes.filter((lt) => lt.is_active);
  const defaultLeaveTypeCode = activeLeaveTypes[0]?.code || "annual";

  const form = useForm<LeaveRequestFormValues>({
    resolver: zodResolver(leaveRequestSchema),
    shouldFocusError: false,
    defaultValues: {
      leave_type_code: defaultLeaveTypeCode,
      is_half_day: false,
      start_date: "",
      end_date: "",
      half_day_period: "morning",
      document_id: "",
      reason: "",
    },
  });

  const watchedIsHalfDay = useWatch({ control: form.control, name: "is_half_day" });
  const watchedStartDate = useWatch({ control: form.control, name: "start_date" });
  const watchedReason = useWatch({ control: form.control, name: "reason" });
  const watchedTypeCode = useWatch({ control: form.control, name: "leave_type_code" });
  const selectedLeaveTypeCode =
    activeLeaveTypes.find((lt) => lt.code === watchedTypeCode)?.code ??
    activeLeaveTypes[0]?.code ??
    watchedTypeCode;

  const intakeChars = countCodePoints(chatInput);
  const isIntakeOverLimit = intakeChars > MAX_LEAVE_INTAKE_MESSAGE_CHARS;
  const reasonChars = countCodePoints(watchedReason);

  const summaryItems: ErrorSummaryItem[] = useMemo(() => {
    const items: ErrorSummaryItem[] = [];
    for (const key of LEAVE_REQUEST_FIELDS) {
      const err = form.formState.errors[key];
      if (!err?.message) continue;
      const el = document.querySelector<HTMLElement>(
        `[data-leave-request-form="true"] [name="${key}"]`
      );
      items.push({
        fieldId: el?.id || undefined,
        label: LEAVE_REQUEST_LABELS[key],
        message: String(err.message),
      });
    }
    for (const msg of formServerErrors) {
      items.push({ message: msg });
    }
    return items;
  }, [form.formState.errors, formServerErrors]);

  const handleRunIntake = async (e: React.FormEvent) => {
    e.preventDefault();
    const trimmed = chatInput.trim();
    if (!trimmed) {
      setIntakeError("Describe your leave request before analyzing.");
      return;
    }
    if (isIntakeOverLimit) {
      setIntakeError(
        `Message must be at most ${MAX_LEAVE_INTAKE_MESSAGE_CHARS.toLocaleString("en-US")} characters.`
      );
      return;
    }
    if (intakeMutation.isPending || isOffline) return;
    setActionError(null);
    setIntakeError(null);
    try {
      const res = await intakeMutation.mutateAsync({
        message: trimmed,
        conversation_context: conversationContext,
      });
      setIntakeResult(res);
      setConversationContext(res.extracted ?? {});
      setChatInput("");
    } catch (err: unknown) {
      if (isAbortError(err)) return;
      const msg = formatApiErrorMessage(err, "Failed to parse leave request.");
      setActionError(msg);
      pushToast({ variant: "error", title: "AI Leave Assistant Error", description: msg });
    }
  };

  const handleConfirmCardSubmit = async () => {
    const card = intakeResult?.confirm_card;
    if (!card || card.policy_check_status === "BLOCKED" || submitMutation.isPending || isOffline) {
      return;
    }
    setActionError(null);
    try {
      const created = await submitMutation.mutateAsync({
        leave_type_id: card.leave_type_id,
        leave_type_code: card.leave_type_code,
        start_date: card.start_date,
        end_date: card.end_date,
        is_half_day: card.is_half_day,
        half_day_period: card.is_half_day ? (card.half_day_period ?? "morning") : undefined,
        reason: card.reason,
        document_id: card.document_id ?? undefined,
        start_workflow: true,
      });
      setIntakeResult(null);
      setConversationContext(null);
      pushToast({
        variant: "success",
        title: "Leave Request Submitted",
        description: `Submitted ${created.leave_type_name} (${created.start_date} to ${created.end_date}, status: ${created.status}).`,
      });
      onSubmitted?.();
    } catch (err: unknown) {
      if (isAbortError(err)) return;
      const msg = formatApiErrorMessage(err, "Failed to submit leave request.");
      setActionError(msg);
      pushToast({ variant: "error", title: "Submission Failed", description: msg });
    }
  };

  const handlePlainFormSubmit = async (values: LeaveRequestFormValues) => {
    if (submitMutation.isPending || isOffline) return;
    setActionError(null);
    setFormServerErrors([]);
    try {
      const created = await submitMutation.mutateAsync({
        leave_type_code: selectedLeaveTypeCode,
        start_date: values.start_date,
        end_date: values.is_half_day ? values.start_date : values.end_date,
        is_half_day: values.is_half_day,
        half_day_period: values.is_half_day ? values.half_day_period : undefined,
        reason: values.reason,
        document_id: values.document_id || undefined,
        start_workflow: true,
      });
      form.reset({
        leave_type_code: selectedLeaveTypeCode,
        is_half_day: false,
        start_date: "",
        end_date: "",
        half_day_period: "morning",
        document_id: "",
        reason: "",
      });
      pushToast({
        variant: "success",
        title: "Leave Request Submitted",
        description: `Submitted ${created.leave_type_name} (${formatDays(created.working_days)} working day(s), status: ${created.status}).`,
      });
      onSubmitted?.();
    } catch (err: unknown) {
      if (isAbortError(err)) return;
      const mapped = mapErrorToForm(err, LEAVE_REQUEST_FIELDS, "Failed to submit leave request.");
      for (const [field, msg] of Object.entries(mapped.fieldErrors)) {
        form.setError(field as keyof LeaveRequestFormValues, { message: msg });
      }
      const desc = describeApiError(err, "Failed to submit leave request.");
      const formatted = desc.action ? `${desc.message} ${desc.action}` : desc.message;
      setFormServerErrors(
        desc.code === "BALANCE_NOT_INITIALIZED" || desc.code === "CROSS_YEAR_REQUEST_NOT_SUPPORTED"
          ? [formatted]
          : mapped.formErrors
      );
      setActionError(formatted);
      setFormSubmitAttempt((c) => c + 1);
      pushToast({ variant: "error", title: desc.title, description: formatted });
    }
  };

  const handlePlainFormInvalid = (_errors: FieldErrors<LeaveRequestFormValues>) => {
    setFormSubmitAttempt((c) => c + 1);
  };

  const confirmCard = intakeResult?.confirm_card ?? null;

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="inline-flex rounded-medium border border-border bg-card p-1">
          <button
            type="button"
            onClick={() => setMode("assistant")}
            className={`inline-flex items-center gap-1.5 rounded-small px-3 py-1.5 text-xs font-semibold transition-colors ${
              mode === "assistant"
                ? "bg-primary text-primary-foreground"
                : "text-muted-foreground hover:text-foreground"
            }`}
          >
            <Bot className="h-3.5 w-3.5" aria-hidden="true" />
            AI Leave Assistant (English / اردو)
          </button>
          <button
            type="button"
            onClick={() => setMode("form")}
            className={`inline-flex items-center gap-1.5 rounded-small px-3 py-1.5 text-xs font-semibold transition-colors ${
              mode === "form"
                ? "bg-primary text-primary-foreground"
                : "text-muted-foreground hover:text-foreground"
            }`}
          >
            <ClipboardList className="h-3.5 w-3.5" aria-hidden="true" />
            Plain Leave Form
          </button>
        </div>
        <span className="text-[11px] text-muted-foreground">
          Deterministic policy rules validate working days, balances, notice &amp; team coverage.
        </span>
      </div>

      {actionError && (
        <div
          role="alert"
          className="rounded-medium border border-destructive/30 bg-destructive/10 px-4 py-3 text-xs text-destructive font-medium"
        >
          {actionError}
        </div>
      )}

      {mode === "assistant" ? (
        <div className="grid grid-cols-1 gap-6 lg:grid-cols-2">
          <Card className="border border-border bg-card shadow-sm">
            <CardHeader>
              <div className="flex items-center justify-between gap-2">
                <div className="flex items-center gap-2">
                  <Sparkles className="h-4 w-4 text-primary" aria-hidden="true" />
                  <CardTitle className="text-base text-foreground">
                    Conversational Leave Intake
                  </CardTitle>
                </div>
                <Badge variant="primary">Bilingual (EN / UR)</Badge>
              </div>
              <CardDescription className="text-xs text-muted-foreground">
                Describe your leave in English, Urdu script, or Roman Urdu (e.g. &quot;Mujhe kal se
                2 din ki annual chutti chahiye&quot;).
              </CardDescription>
            </CardHeader>
            <CardContent className="space-y-4">
              {intakeResult?.status === "needs_clarification" &&
                intakeResult.clarifying_question && (
                  <div
                    role="status"
                    aria-live="polite"
                    className="rounded-medium border border-warning/30 bg-warning/10 p-3 text-xs text-warning space-y-1"
                  >
                    <p className="font-bold text-foreground">Assistant Clarifying Question:</p>
                    <p dir="auto">{intakeResult.clarifying_question}</p>
                  </div>
                )}

              <form noValidate onSubmit={handleRunIntake} className="space-y-3">
                <Field>
                  <FieldLabel required className="text-xs">
                    Leave Request Message
                  </FieldLabel>
                  <FieldControl>
                    <Textarea
                      dir="auto"
                      rows={3}
                      required
                      value={chatInput}
                      onChange={(e) => {
                        setChatInput(e.target.value);
                        if (intakeError) setIntakeError(null);
                      }}
                      disabled={intakeMutation.isPending || isOffline}
                      placeholder="e.g. Need annual leave from 2026-12-07 to 2026-12-08 for family wedding"
                      className="bg-card text-xs"
                    />
                  </FieldControl>
                  <div className="flex items-start justify-between gap-2">
                    <FieldError announce="assertive">
                      {isIntakeOverLimit
                        ? `Message exceeds the ${MAX_LEAVE_INTAKE_MESSAGE_CHARS.toLocaleString("en-US")}-character limit.`
                        : intakeError}
                    </FieldError>
                    <CharacterCounter current={intakeChars} max={MAX_LEAVE_INTAKE_MESSAGE_CHARS} />
                  </div>
                </Field>
                <div className="flex flex-wrap items-center gap-2">
                  <Button
                    type="submit"
                    disabled={
                      intakeMutation.isPending ||
                      !chatInput.trim() ||
                      isIntakeOverLimit ||
                      isOffline
                    }
                    className="bg-primary text-primary-foreground hover:bg-primary-hover inline-flex items-center gap-1.5 text-xs"
                  >
                    <Send className="h-3.5 w-3.5" aria-hidden="true" />
                    {intakeMutation.isPending ? "Analyzing..." : "Analyze Leave Request"}
                  </Button>
                  {(intakeResult || conversationContext) && (
                    <Button
                      type="button"
                      variant="outline"
                      onClick={() => {
                        setIntakeResult(null);
                        setConversationContext(null);
                        setChatInput("");
                        setIntakeError(null);
                      }}
                      className="text-xs"
                    >
                      Start Over
                    </Button>
                  )}
                </div>
              </form>
            </CardContent>
          </Card>

          <Card className="border border-border bg-card shadow-sm">
            <CardHeader>
              <div className="flex items-center justify-between gap-2">
                <CardTitle className="text-base text-foreground">
                  Pre-Submission Confirm Card
                </CardTitle>
                {confirmCard && <PolicyCheckBadge status={confirmCard.policy_check_status} />}
              </div>
              <CardDescription className="text-xs text-muted-foreground">
                Code-verified working days, balance impact, and deterministic policy rules.
              </CardDescription>
            </CardHeader>
            <CardContent>
              {!confirmCard ? (
                <div className="rounded-medium border border-dashed border-border bg-background px-4 py-8 text-center text-xs text-muted-foreground">
                  Submit a message to generate a verified Confirm Card before applying.
                </div>
              ) : (
                <div className="space-y-4 text-xs">
                  <dl className="grid grid-cols-2 gap-2.5 rounded-small border border-border bg-background p-3">
                    <div>
                      <dt className="text-[11px] text-muted-foreground">Leave Type</dt>
                      <dd className="font-bold text-foreground">{confirmCard.leave_type_name}</dd>
                    </div>
                    <div>
                      <dt className="text-[11px] text-muted-foreground">Working Days</dt>
                      <dd className="font-bold text-primary">
                        {formatDays(confirmCard.working_days)} day(s)
                        {confirmCard.is_half_day
                          ? ` (${confirmCard.half_day_period || "half"})`
                          : ""}
                      </dd>
                    </div>
                    <div>
                      <dt className="text-[11px] text-muted-foreground">Dates</dt>
                      <dd className="font-semibold text-foreground">
                        {confirmCard.start_date} to {confirmCard.end_date}
                      </dd>
                    </div>
                    <div>
                      <dt className="text-[11px] text-muted-foreground">Balance Impact</dt>
                      <dd className="font-semibold text-foreground">
                        {formatDays(confirmCard.balance_before)} &rarr;{" "}
                        <span className="text-primary">
                          {formatDays(confirmCard.balance_after)}
                        </span>
                      </dd>
                    </div>
                    <div className="col-span-2">
                      <dt className="text-[11px] text-muted-foreground">Reason</dt>
                      <dd className="font-medium text-foreground">{confirmCard.reason}</dd>
                    </div>
                  </dl>

                  {confirmCard.policy_check_reasons &&
                    confirmCard.policy_check_reasons.length > 0 && (
                      <div className="space-y-1.5">
                        <p className="text-[11px] font-bold uppercase tracking-wide text-foreground">
                          Policy Rule Breakdown
                        </p>
                        <ul className="space-y-1">
                          {confirmCard.policy_check_reasons.map((item, i) => {
                            const st = (item.status || "OK").toUpperCase();
                            const tone =
                              st === "BLOCKED"
                                ? "border-destructive/30 bg-destructive/10 text-destructive"
                                : st === "VIOLATION"
                                  ? "border-warning/30 bg-warning/10 text-warning"
                                  : "border-success/30 bg-success/10 text-success";
                            return (
                              <li
                                key={`${item.rule}-${i}`}
                                className={`flex items-start gap-2 rounded-small border px-2.5 py-1.5 text-[11px] ${tone}`}
                              >
                                {st === "BLOCKED" ? (
                                  <ShieldAlert className="h-3.5 w-3.5 shrink-0 mt-0.5" />
                                ) : st === "VIOLATION" ? (
                                  <AlertTriangle className="h-3.5 w-3.5 shrink-0 mt-0.5" />
                                ) : (
                                  <CheckCircle2 className="h-3.5 w-3.5 shrink-0 mt-0.5" />
                                )}
                                <div>
                                  <span className="font-bold uppercase mr-1">[{st}]</span>
                                  <span>{item.message}</span>
                                  {(item.code === "BALANCE_NOT_INITIALIZED" ||
                                    item.code === "CROSS_YEAR_REQUEST_NOT_SUPPORTED") && (
                                    <span className="block mt-0.5 text-[10px] opacity-90">
                                      {describeApiError(item.code).action}
                                    </span>
                                  )}
                                </div>
                              </li>
                            );
                          })}
                        </ul>
                      </div>
                    )}

                  {confirmCard.policy_check_status === "VIOLATION" && (
                    <p className="text-[11px] text-warning bg-warning/10 border border-warning/30 rounded-small px-3 py-2">
                      Policy violations trigger a mandatory Stage 2 HR Head exception approval
                      alongside manager approval.
                    </p>
                  )}

                  <Button
                    type="button"
                    disabled={
                      confirmCard.policy_check_status === "BLOCKED" ||
                      submitMutation.isPending ||
                      isOffline
                    }
                    onClick={() => void handleConfirmCardSubmit()}
                    className="w-full bg-sidebar text-sidebar-foreground hover:bg-primary hover:text-primary-foreground text-xs"
                  >
                    {submitMutation.isPending
                      ? "Submitting Request..."
                      : confirmCard.policy_check_status === "BLOCKED"
                        ? "Blocked by Leave Policy"
                        : "Confirm & Submit Leave Request"}
                  </Button>
                </div>
              )}
            </CardContent>
          </Card>
        </div>
      ) : (
        <Card className="border border-border bg-card shadow-sm max-w-2xl">
          <CardHeader>
            <div className="flex items-center gap-2">
              <CalendarPlus className="h-4 w-4 text-primary" aria-hidden="true" />
              <CardTitle className="text-base text-foreground">
                Structured Leave Application
              </CardTitle>
            </div>
            <CardDescription className="text-xs text-muted-foreground">
              Submit dates directly to the leave reservation ledger and manager approval workflow.
            </CardDescription>
          </CardHeader>
          <CardContent>
            <Form {...form}>
              <form
                noValidate
                data-leave-request-form="true"
                onSubmit={form.handleSubmit(handlePlainFormSubmit, handlePlainFormInvalid)}
                className="space-y-4 text-xs"
              >
                <ErrorSummary items={summaryItems} submitAttempt={formSubmitAttempt} />

                <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
                  <FormField
                    control={form.control}
                    name="leave_type_code"
                    render={({ field }) => (
                      <FormItem>
                        <FormLabel required>Leave Type</FormLabel>
                        <FormControl>
                          <Select
                            {...field}
                            value={selectedLeaveTypeCode}
                            disabled={submitMutation.isPending || isOffline}
                            className="bg-card text-xs"
                          >
                            {activeLeaveTypes.length === 0 ? (
                              <option value="annual">Annual Leave</option>
                            ) : (
                              activeLeaveTypes.map((lt) => (
                                <option key={lt.id} value={lt.code}>
                                  {lt.name} ({lt.code})
                                </option>
                              ))
                            )}
                          </Select>
                        </FormControl>
                        <FormMessage />
                      </FormItem>
                    )}
                  />

                  <FormField
                    control={form.control}
                    name="is_half_day"
                    render={({ field }) => (
                      <FormItem className="flex flex-col justify-end pb-2">
                        <div className="flex items-center gap-2">
                          <FormControl>
                            <Checkbox
                              id={halfDayId}
                              checked={field.value}
                              onCheckedChange={(checked) => {
                                const next = checked === true;
                                field.onChange(next);
                                if (next && watchedStartDate) {
                                  form.setValue("end_date", watchedStartDate);
                                }
                              }}
                            />
                          </FormControl>
                          <Label
                            htmlFor={halfDayId}
                            className="cursor-pointer font-semibold text-foreground"
                          >
                            Half-Day Leave (0.5 day)
                          </Label>
                        </div>
                      </FormItem>
                    )}
                  />

                  <FormField
                    control={form.control}
                    name="start_date"
                    render={({ field }) => (
                      <FormItem>
                        <FormLabel required>Start Date</FormLabel>
                        <FormControl>
                          <Input
                            {...field}
                            type="date"
                            required
                            onChange={(e) => {
                              field.onChange(e);
                              if (watchedIsHalfDay || !form.getValues("end_date")) {
                                form.setValue("end_date", e.target.value);
                              }
                            }}
                            className="bg-card text-xs"
                          />
                        </FormControl>
                        <FormMessage />
                      </FormItem>
                    )}
                  />

                  <FormField
                    control={form.control}
                    name="end_date"
                    render={({ field }) => (
                      <FormItem>
                        <FormLabel required={!watchedIsHalfDay}>End Date</FormLabel>
                        <FormControl>
                          <Input
                            {...field}
                            type="date"
                            value={watchedIsHalfDay ? watchedStartDate : field.value}
                            disabled={watchedIsHalfDay}
                            required={!watchedIsHalfDay}
                            className="bg-card text-xs"
                          />
                        </FormControl>
                        <FormMessage />
                      </FormItem>
                    )}
                  />

                  {watchedIsHalfDay && (
                    <FormField
                      control={form.control}
                      name="half_day_period"
                      render={({ field }) => (
                        <FormItem>
                          <FormLabel>Half-Day Period</FormLabel>
                          <FormControl>
                            <Select {...field} className="bg-card text-xs">
                              <option value="morning">Morning (First Half)</option>
                              <option value="afternoon">Afternoon (Second Half)</option>
                            </Select>
                          </FormControl>
                          <FormMessage />
                        </FormItem>
                      )}
                    />
                  )}

                  <div className={watchedIsHalfDay ? "" : "sm:col-span-2"}>
                    <FormField
                      control={form.control}
                      name="document_id"
                      render={({ field }) => (
                        <FormItem>
                          <FormLabel>Supporting Document ID (Optional Vault UUID)</FormLabel>
                          <FormControl>
                            <Input
                              {...field}
                              type="text"
                              placeholder="Optional employee document UUID for medical leave"
                              className="bg-card text-xs"
                            />
                          </FormControl>
                          <FormMessage />
                        </FormItem>
                      )}
                    />
                  </div>
                </div>

                <FormField
                  control={form.control}
                  name="reason"
                  render={({ field }) => (
                    <FormItem>
                      <FormLabel required>Reason</FormLabel>
                      <FormControl>
                        <Textarea
                          {...field}
                          rows={3}
                          dir="auto"
                          required
                          placeholder="Provide reason for leave..."
                          className="bg-card text-xs"
                        />
                      </FormControl>
                      <div className="flex items-start justify-between gap-2">
                        <FormMessage />
                        <CharacterCounter current={reasonChars} max={MAX_LEAVE_REASON_CHARS} />
                      </div>
                    </FormItem>
                  )}
                />

                <Button
                  type="submit"
                  disabled={submitMutation.isPending || isOffline}
                  className="bg-primary text-primary-foreground hover:bg-primary-hover inline-flex items-center gap-1.5 text-xs"
                >
                  <Send className="h-3.5 w-3.5" aria-hidden="true" />
                  {submitMutation.isPending ? "Submitting..." : "Submit Leave Request"}
                </Button>
              </form>
            </Form>
          </CardContent>
        </Card>
      )}
    </div>
  );
}
