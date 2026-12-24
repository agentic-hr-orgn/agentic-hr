"use client";

import React, { useMemo, useState } from "react";
import { useParams, useRouter } from "next/navigation";
import Link from "next/link";
import { AlertTriangle, ArrowLeft, FileEdit, Save } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { CharacterCounter } from "@/components/ui/character-counter";
import { ErrorSummary, type ErrorSummaryItem } from "@/components/ui/error-summary";
import { Field, FieldControl, FieldError, FieldLabel } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { Select } from "@/components/ui/select";
import { Textarea } from "@/components/ui/textarea";
import { useApprovalDetails, useResubmitMutation } from "@/hooks/use-approvals";
import { useHydrated } from "@/hooks/use-hydrated";
import { mapErrorToForm, parseDecimal } from "@/lib/form-utils";
import {
  countCodePoints,
  MAX_CANDIDATE_NAME_CHARS,
  MAX_CANDIDATE_POSITION_CHARS,
  MAX_LEAVE_APPROVAL_REASON_CHARS,
  MAX_PAYROLL_JUSTIFICATION_CHARS,
  MAX_POLICY_EXCEPTION_DESC_CHARS,
  MAX_POLICY_EXCEPTION_IMPACT_CHARS,
  MAX_POLICY_EXCEPTION_NAME_CHARS,
  MIN_CANDIDATE_NAME_CHARS,
  MIN_CANDIDATE_POSITION_CHARS,
  MIN_LEAVE_APPROVAL_REASON_CHARS,
  MIN_PAYROLL_JUSTIFICATION_CHARS,
  MIN_POLICY_EXCEPTION_DESC_CHARS,
  MIN_POLICY_EXCEPTION_IMPACT_CHARS,
  MIN_POLICY_EXCEPTION_NAME_CHARS,
} from "@/lib/limits";

type CorrectionFormState = Record<string, string>;

const FIELD_LABELS: Record<string, string> = {
  leave_type: "Leave Category",
  days_count: "Duration (Days)",
  start_date: "Start Date",
  end_date: "End Date",
  reason: "Reason / Justification",
  candidate_name: "Candidate Name",
  candidate_email: "Candidate Email",
  position: "Proposed Position",
  offered_salary_pkr: "Offered Monthly Salary (PKR)",
  employee_name: "Employee Name",
  employee_id: "Employee ID",
  bonus_pkr: "Discretionary Bonus (PKR)",
  deduction_pkr: "Payroll Deduction (PKR)",
  justification: "Audit Justification",
  policy_name: "Policy Name",
  exception_description: "Exception Description",
  impact_assessment: "Impact Assessment",
};

const ALL_FIELD_NAMES = Object.keys(FIELD_LABELS);

function toStringRecord(payload: Record<string, unknown> | undefined): CorrectionFormState {
  const next: CorrectionFormState = {};
  if (!payload) return next;
  for (const [key, value] of Object.entries(payload)) {
    if (value === null || value === undefined) {
      next[key] = "";
    } else if (typeof value === "string") {
      next[key] = value;
    } else if (typeof value === "number" || typeof value === "boolean") {
      next[key] = String(value);
    }
  }
  return next;
}

export default function ApprovalCorrectionPage() {
  const hydrated = useHydrated();
  const params = useParams();
  const router = useRouter();
  const id = typeof params?.id === "string" ? params.id : "";

  const { data: approval, isLoading, error } = useApprovalDetails(id);
  const resubmitMutation = useResubmitMutation();

  const [draftEdits, setDraftEdits] = useState<CorrectionFormState>({});
  const [fieldErrors, setFieldErrors] = useState<Record<string, string>>({});
  const [serverErrors, setServerErrors] = useState<string[]>([]);
  const [submitAttempt, setSubmitAttempt] = useState(0);

  const formData: CorrectionFormState = useMemo(() => {
    const base = toStringRecord(approval?.payload);
    return { ...base, ...draftEdits };
  }, [approval?.payload, draftEdits]);

  const setField = (key: string, value: string) => {
    setDraftEdits((prev) => ({ ...prev, [key]: value }));
    if (fieldErrors[key]) {
      setFieldErrors((prev) => {
        const next = { ...prev };
        delete next[key];
        return next;
      });
    }
  };

  const parsedBonus = parseDecimal(formData.bonus_pkr ?? "0", { min: 0, decimals: 0 });
  const parsedDeduction = parseDecimal(formData.deduction_pkr ?? "0", { min: 0, decimals: 0 });
  const calculatedNetPayroll =
    (parsedBonus.ok ? parsedBonus.value : 0) - (parsedDeduction.ok ? parsedDeduction.value : 0);

  const summaryItems: ErrorSummaryItem[] = useMemo(() => {
    const items: ErrorSummaryItem[] = [];
    for (const [key, msg] of Object.entries(fieldErrors)) {
      const el = document.querySelector<HTMLElement>(
        `[data-correction-form="true"] [name="${key}"]`
      );
      items.push({
        fieldId: el?.id || undefined,
        label: FIELD_LABELS[key] ?? key,
        message: msg,
      });
    }
    for (const msg of serverErrors) {
      items.push({ message: msg });
    }
    return items;
  }, [fieldErrors, serverErrors]);

  if (!hydrated || isLoading) {
    return (
      <div className="flex h-64 items-center justify-center p-8 text-sm text-muted-foreground">
        Loading approval draft for correction...
      </div>
    );
  }

  if (error || !approval) {
    return (
      <div className="space-y-4 p-8 text-center">
        <p className="text-sm font-semibold text-destructive">Failed to load approval request.</p>
        <Link href="/approvals">
          <Button variant="outline" size="sm">
            <ArrowLeft className="mr-1.5 h-4 w-4" aria-hidden="true" /> Back to Approvals
          </Button>
        </Link>
      </div>
    );
  }

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    const errors: Record<string, string> = {};
    const payload: Record<string, unknown> = { ...(approval.payload ?? {}) };

    if (approval.approval_type === "leave_request") {
      const leaveType = (formData.leave_type || "annual").trim();
      const daysRes = parseDecimal(formData.days_count ?? "", {
        min: 0.5,
        max: 90,
        decimals: 1,
        label: "Duration (Days)",
      });
      if (!daysRes.ok) errors.days_count = daysRes.message;

      const startDate = (formData.start_date || "").trim();
      const endDate = (formData.end_date || "").trim();
      if (!/^\d{4}-\d{2}-\d{2}$/.test(startDate)) errors.start_date = "Start date is required.";
      if (!/^\d{4}-\d{2}-\d{2}$/.test(endDate)) {
        errors.end_date = "End date is required.";
      } else if (startDate && endDate < startDate) {
        errors.end_date = "End date must be greater than or equal to start date.";
      }

      const reason = (formData.reason || "").trim();
      const reasonLen = countCodePoints(reason);
      if (reasonLen < MIN_LEAVE_APPROVAL_REASON_CHARS) {
        errors.reason = `Leave reason must be at least ${MIN_LEAVE_APPROVAL_REASON_CHARS} characters.`;
      } else if (reasonLen > MAX_LEAVE_APPROVAL_REASON_CHARS) {
        errors.reason = `Leave reason must be at most ${MAX_LEAVE_APPROVAL_REASON_CHARS} characters.`;
      }

      payload.leave_type = leaveType;
      if (daysRes.ok) payload.days_count = daysRes.value;
      payload.start_date = startDate;
      payload.end_date = endDate;
      payload.reason = reason;
    } else if (approval.approval_type === "candidate_offer") {
      const candidateName = (formData.candidate_name || "").trim();
      const nameLen = countCodePoints(candidateName);
      if (nameLen < MIN_CANDIDATE_NAME_CHARS || nameLen > MAX_CANDIDATE_NAME_CHARS) {
        errors.candidate_name = `Candidate name must be between ${MIN_CANDIDATE_NAME_CHARS} and ${MAX_CANDIDATE_NAME_CHARS} characters.`;
      }

      const candidateEmail = (formData.candidate_email || "").trim();
      if (!/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(candidateEmail)) {
        errors.candidate_email = "Enter a valid candidate email address.";
      }

      const position = (formData.position || "").trim();
      const posLen = countCodePoints(position);
      if (posLen < MIN_CANDIDATE_POSITION_CHARS || posLen > MAX_CANDIDATE_POSITION_CHARS) {
        errors.position = `Position must be between ${MIN_CANDIDATE_POSITION_CHARS} and ${MAX_CANDIDATE_POSITION_CHARS} characters.`;
      }

      const salaryRes = parseDecimal(formData.offered_salary_pkr ?? "", {
        min: 1,
        decimals: 0,
        label: "Offered Monthly Salary (PKR)",
      });
      if (!salaryRes.ok) errors.offered_salary_pkr = salaryRes.message;

      const startDate = (formData.start_date || "").trim();
      if (!/^\d{4}-\d{2}-\d{2}$/.test(startDate)) {
        errors.start_date = "Anticipated joining date is required.";
      }

      payload.candidate_name = candidateName;
      payload.candidate_email = candidateEmail;
      payload.position = position;
      if (salaryRes.ok) payload.offered_salary_pkr = salaryRes.value;
      payload.start_date = startDate;
    } else if (approval.approval_type === "payroll_override") {
      const employeeName = (formData.employee_name || "").trim();
      if (!employeeName) errors.employee_name = "Employee name is required.";

      const employeeId = (formData.employee_id || "").trim();
      if (!employeeId) errors.employee_id = "Employee ID is required.";

      const bonusRes = parseDecimal(formData.bonus_pkr ?? "0", {
        min: 0,
        decimals: 0,
        label: "Discretionary Bonus (PKR)",
      });
      if (!bonusRes.ok) errors.bonus_pkr = bonusRes.message;

      const deductionRes = parseDecimal(formData.deduction_pkr ?? "0", {
        min: 0,
        decimals: 0,
        label: "Payroll Deduction (PKR)",
      });
      if (!deductionRes.ok) errors.deduction_pkr = deductionRes.message;

      if (bonusRes.ok && deductionRes.ok && bonusRes.value === 0 && deductionRes.value === 0) {
        errors.bonus_pkr = "Specify at least one non-zero bonus or deduction amount.";
      }

      const justification = (formData.justification || "").trim();
      const justLen = countCodePoints(justification);
      if (justLen < MIN_PAYROLL_JUSTIFICATION_CHARS) {
        errors.justification = `Audit justification must be at least ${MIN_PAYROLL_JUSTIFICATION_CHARS} characters.`;
      } else if (justLen > MAX_PAYROLL_JUSTIFICATION_CHARS) {
        errors.justification = `Audit justification must be at most ${MAX_PAYROLL_JUSTIFICATION_CHARS} characters.`;
      }

      payload.employee_name = employeeName;
      payload.employee_id = employeeId;
      if (bonusRes.ok) payload.bonus_pkr = bonusRes.value;
      if (deductionRes.ok) payload.deduction_pkr = deductionRes.value;
      payload.justification = justification;
    } else if (approval.approval_type === "policy_exception") {
      const policyName = (formData.policy_name || "").trim();
      const nameLen = countCodePoints(policyName);
      if (nameLen < MIN_POLICY_EXCEPTION_NAME_CHARS || nameLen > MAX_POLICY_EXCEPTION_NAME_CHARS) {
        errors.policy_name = `Policy name must be between ${MIN_POLICY_EXCEPTION_NAME_CHARS} and ${MAX_POLICY_EXCEPTION_NAME_CHARS} characters.`;
      }

      const desc = (formData.exception_description || "").trim();
      const descLen = countCodePoints(desc);
      if (descLen < MIN_POLICY_EXCEPTION_DESC_CHARS || descLen > MAX_POLICY_EXCEPTION_DESC_CHARS) {
        errors.exception_description = `Exception description must be between ${MIN_POLICY_EXCEPTION_DESC_CHARS} and ${MAX_POLICY_EXCEPTION_DESC_CHARS} characters.`;
      }

      const impact = (formData.impact_assessment || "").trim();
      const impactLen = countCodePoints(impact);
      if (
        impactLen < MIN_POLICY_EXCEPTION_IMPACT_CHARS ||
        impactLen > MAX_POLICY_EXCEPTION_IMPACT_CHARS
      ) {
        errors.impact_assessment = `Impact assessment must be between ${MIN_POLICY_EXCEPTION_IMPACT_CHARS} and ${MAX_POLICY_EXCEPTION_IMPACT_CHARS} characters.`;
      }

      payload.policy_name = policyName;
      payload.exception_description = desc;
      payload.impact_assessment = impact;
    }

    if (Object.keys(errors).length > 0) {
      setFieldErrors(errors);
      setServerErrors([]);
      setSubmitAttempt((c) => c + 1);
      return;
    }

    setFieldErrors({});
    setServerErrors([]);

    try {
      await resubmitMutation.mutateAsync({
        id: approval.id,
        payload,
      });
      router.push("/approvals");
    } catch (err: unknown) {
      const mapped = mapErrorToForm(err, ALL_FIELD_NAMES, "Failed to resubmit corrected draft.");
      setFieldErrors(mapped.fieldErrors as Record<string, string>);
      setServerErrors(mapped.formErrors);
      setSubmitAttempt((c) => c + 1);
    }
  };

  return (
    <div className="max-w-4xl mx-auto space-y-6 pb-12">
      <div className="flex items-center gap-2">
        <Link href="/approvals">
          <Button variant="outline" size="sm" className="flex items-center gap-1.5 text-xs">
            <ArrowLeft className="h-3.5 w-3.5" aria-hidden="true" />
            Back to Approvals Inbox
          </Button>
        </Link>
      </div>

      <div>
        <div className="flex items-center gap-2 mb-1">
          <Badge variant="outline" className="bg-warning/10 text-warning border-warning/30">
            Round {approval.current_revision + 1} Draft
          </Badge>
          <span className="text-xs text-muted-foreground font-mono">
            ID: {approval.id.slice(0, 8)}
          </span>
        </div>
        <h1 className="text-2xl font-bold tracking-tight text-foreground">
          Correct &amp; Resubmit Approval Request
        </h1>
        <p className="text-sm text-muted-foreground">
          Amend the returned draft according to the reviewer&apos;s instructions and resubmit for
          renewed governance review.
        </p>
      </div>

      <div className="rounded-lg border border-warning/30 bg-warning/10 p-5 shadow-xs">
        <div className="flex items-start gap-3">
          <AlertTriangle className="h-5 w-5 text-warning mt-0.5 flex-shrink-0" aria-hidden="true" />
          <div className="space-y-1.5 flex-grow">
            <h4 className="font-semibold text-sm text-warning">
              Reviewer Correction Instructions (from {approval.decider_name || "Approver"})
            </h4>
            <div className="rounded-md border border-warning/30 bg-card p-3 text-xs text-warning whitespace-pre-wrap font-sans">
              {approval.decision_reason ||
                "Please review and revise the requested fields before resubmitting."}
            </div>
            <p className="text-[11px] text-warning">
              Your resubmission will advance this request to{" "}
              <span className="font-semibold">Round {approval.current_revision + 1}</span> and
              notify the assigned approver ({approval.approver_role}).
            </p>
          </div>
        </div>
      </div>

      <form noValidate data-correction-form="true" onSubmit={(e) => void handleSubmit(e)}>
        <Card className="border border-border shadow-sm">
          <CardHeader className="border-b bg-muted/50 pb-4">
            <CardTitle className="text-base text-foreground flex items-center gap-2">
              <FileEdit className="h-4 w-4 text-primary" aria-hidden="true" />
              Edit Request Parameters
            </CardTitle>
            <CardDescription className="text-xs">
              All modifications are strictly audited and compared against previous round snapshots.
            </CardDescription>
          </CardHeader>

          <CardContent className="space-y-5 pt-5">
            <ErrorSummary items={summaryItems} submitAttempt={submitAttempt} />

            {/* 1. Leave Request Fields */}
            {approval.approval_type === "leave_request" && (
              <div className="space-y-4">
                <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
                  <Field>
                    <FieldLabel className="text-xs font-semibold text-muted-foreground">
                      Leave Category
                    </FieldLabel>
                    <FieldControl>
                      <Select
                        name="leave_type"
                        value={formData.leave_type || "annual"}
                        onChange={(e) => setField("leave_type", e.target.value)}
                        className="bg-card text-xs"
                      >
                        <option value="annual">Annual Leave</option>
                        <option value="casual">Casual Leave</option>
                        <option value="sick">Sick Leave</option>
                        <option value="maternity">Maternity Leave</option>
                        <option value="paternity">Paternity Leave</option>
                        <option value="unpaid">Unpaid Leave</option>
                      </Select>
                    </FieldControl>
                    <FieldError>{fieldErrors.leave_type}</FieldError>
                  </Field>

                  <Field>
                    <FieldLabel required className="text-xs font-semibold text-muted-foreground">
                      Duration (Days)
                    </FieldLabel>
                    <FieldControl>
                      <Input
                        name="days_count"
                        type="text"
                        inputMode="decimal"
                        required
                        value={formData.days_count ?? "1"}
                        onChange={(e) => setField("days_count", e.target.value)}
                        className="bg-card text-xs"
                      />
                    </FieldControl>
                    <FieldError>{fieldErrors.days_count}</FieldError>
                  </Field>

                  <Field>
                    <FieldLabel required className="text-xs font-semibold text-muted-foreground">
                      Start Date
                    </FieldLabel>
                    <FieldControl>
                      <Input
                        name="start_date"
                        type="date"
                        required
                        value={formData.start_date || ""}
                        onChange={(e) => setField("start_date", e.target.value)}
                        className="bg-card text-xs"
                      />
                    </FieldControl>
                    <FieldError>{fieldErrors.start_date}</FieldError>
                  </Field>

                  <Field>
                    <FieldLabel required className="text-xs font-semibold text-muted-foreground">
                      End Date
                    </FieldLabel>
                    <FieldControl>
                      <Input
                        name="end_date"
                        type="date"
                        required
                        value={formData.end_date || ""}
                        onChange={(e) => setField("end_date", e.target.value)}
                        className="bg-card text-xs"
                      />
                    </FieldControl>
                    <FieldError>{fieldErrors.end_date}</FieldError>
                  </Field>
                </div>

                <Field>
                  <FieldLabel required className="text-xs font-semibold text-muted-foreground">
                    Reason / Justification
                  </FieldLabel>
                  <FieldControl>
                    <Textarea
                      name="reason"
                      dir="auto"
                      rows={3}
                      required
                      value={formData.reason || ""}
                      onChange={(e) => setField("reason", e.target.value)}
                      className="bg-card text-xs"
                    />
                  </FieldControl>
                  <div className="flex items-start justify-between gap-2">
                    <FieldError>{fieldErrors.reason}</FieldError>
                    <CharacterCounter
                      current={countCodePoints(formData.reason || "")}
                      max={MAX_LEAVE_APPROVAL_REASON_CHARS}
                    />
                  </div>
                </Field>
              </div>
            )}

            {/* 2. Candidate Offer Fields */}
            {approval.approval_type === "candidate_offer" && (
              <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
                <Field>
                  <FieldLabel required className="text-xs font-semibold text-muted-foreground">
                    Candidate Name
                  </FieldLabel>
                  <FieldControl>
                    <Input
                      name="candidate_name"
                      type="text"
                      required
                      value={formData.candidate_name || ""}
                      onChange={(e) => setField("candidate_name", e.target.value)}
                      className="bg-card text-xs"
                    />
                  </FieldControl>
                  <FieldError>{fieldErrors.candidate_name}</FieldError>
                </Field>

                <Field>
                  <FieldLabel required className="text-xs font-semibold text-muted-foreground">
                    Candidate Email
                  </FieldLabel>
                  <FieldControl>
                    <Input
                      name="candidate_email"
                      type="email"
                      required
                      value={formData.candidate_email || ""}
                      onChange={(e) => setField("candidate_email", e.target.value)}
                      className="bg-card text-xs"
                    />
                  </FieldControl>
                  <FieldError>{fieldErrors.candidate_email}</FieldError>
                </Field>

                <Field>
                  <FieldLabel required className="text-xs font-semibold text-muted-foreground">
                    Proposed Position
                  </FieldLabel>
                  <FieldControl>
                    <Input
                      name="position"
                      type="text"
                      required
                      value={formData.position || ""}
                      onChange={(e) => setField("position", e.target.value)}
                      className="bg-card text-xs"
                    />
                  </FieldControl>
                  <FieldError>{fieldErrors.position}</FieldError>
                </Field>

                <Field>
                  <FieldLabel required className="text-xs font-semibold text-muted-foreground">
                    Offered Monthly Salary (PKR)
                  </FieldLabel>
                  <FieldControl>
                    <Input
                      name="offered_salary_pkr"
                      type="text"
                      inputMode="numeric"
                      required
                      value={formData.offered_salary_pkr ?? ""}
                      onChange={(e) => setField("offered_salary_pkr", e.target.value)}
                      className="bg-card text-xs font-semibold"
                    />
                  </FieldControl>
                  <FieldError>{fieldErrors.offered_salary_pkr}</FieldError>
                </Field>

                <Field>
                  <FieldLabel required className="text-xs font-semibold text-muted-foreground">
                    Anticipated Joining Date
                  </FieldLabel>
                  <FieldControl>
                    <Input
                      name="start_date"
                      type="date"
                      required
                      value={formData.start_date || ""}
                      onChange={(e) => setField("start_date", e.target.value)}
                      className="bg-card text-xs"
                    />
                  </FieldControl>
                  <FieldError>{fieldErrors.start_date}</FieldError>
                </Field>
              </div>
            )}

            {/* 3. Payroll Override Fields with Live Recalculation */}
            {approval.approval_type === "payroll_override" && (
              <div className="space-y-4">
                <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
                  <Field>
                    <FieldLabel required className="text-xs font-semibold text-muted-foreground">
                      Employee Name
                    </FieldLabel>
                    <FieldControl>
                      <Input
                        name="employee_name"
                        type="text"
                        required
                        value={formData.employee_name || ""}
                        onChange={(e) => setField("employee_name", e.target.value)}
                        className="bg-card text-xs"
                      />
                    </FieldControl>
                    <FieldError>{fieldErrors.employee_name}</FieldError>
                  </Field>

                  <Field>
                    <FieldLabel required className="text-xs font-semibold text-muted-foreground">
                      Employee ID
                    </FieldLabel>
                    <FieldControl>
                      <Input
                        name="employee_id"
                        type="text"
                        required
                        value={formData.employee_id || ""}
                        onChange={(e) => setField("employee_id", e.target.value)}
                        className="bg-card font-mono text-xs"
                      />
                    </FieldControl>
                    <FieldError>{fieldErrors.employee_id}</FieldError>
                  </Field>

                  <Field>
                    <FieldLabel className="text-xs font-semibold text-muted-foreground">
                      Discretionary Bonus (PKR)
                    </FieldLabel>
                    <FieldControl>
                      <Input
                        name="bonus_pkr"
                        type="text"
                        inputMode="numeric"
                        value={formData.bonus_pkr ?? "0"}
                        onChange={(e) => setField("bonus_pkr", e.target.value)}
                        className="bg-card text-xs font-semibold text-success"
                      />
                    </FieldControl>
                    <FieldError>{fieldErrors.bonus_pkr}</FieldError>
                  </Field>

                  <Field>
                    <FieldLabel className="text-xs font-semibold text-muted-foreground">
                      Payroll Deduction (PKR)
                    </FieldLabel>
                    <FieldControl>
                      <Input
                        name="deduction_pkr"
                        type="text"
                        inputMode="numeric"
                        value={formData.deduction_pkr ?? "0"}
                        onChange={(e) => setField("deduction_pkr", e.target.value)}
                        className="bg-card text-xs font-semibold text-destructive"
                      />
                    </FieldControl>
                    <FieldError>{fieldErrors.deduction_pkr}</FieldError>
                  </Field>
                </div>

                <div className="rounded-md border border-primary/20 bg-primary/5 p-3 flex items-center justify-between">
                  <div>
                    <span className="text-xs font-medium text-muted-foreground">
                      Deterministic Net Payroll Adjustment:
                    </span>
                    <p className="text-sm font-bold text-foreground">
                      {calculatedNetPayroll >= 0 ? "+" : ""}
                      PKR {calculatedNetPayroll.toLocaleString("en-US")}
                    </p>
                  </div>
                  <Badge
                    variant="outline"
                    className="bg-card text-primary border-primary/30 text-xs"
                  >
                    Auto-Calculated
                  </Badge>
                </div>

                <Field>
                  <FieldLabel required className="text-xs font-semibold text-muted-foreground">
                    Audit Justification
                  </FieldLabel>
                  <FieldControl>
                    <Textarea
                      name="justification"
                      dir="auto"
                      rows={3}
                      required
                      value={formData.justification || ""}
                      onChange={(e) => setField("justification", e.target.value)}
                      className="bg-card text-xs"
                    />
                  </FieldControl>
                  <div className="flex items-start justify-between gap-2">
                    <FieldError>{fieldErrors.justification}</FieldError>
                    <CharacterCounter
                      current={countCodePoints(formData.justification || "")}
                      max={MAX_PAYROLL_JUSTIFICATION_CHARS}
                    />
                  </div>
                </Field>
              </div>
            )}

            {/* 4. Policy Exception Fields */}
            {approval.approval_type === "policy_exception" && (
              <div className="space-y-4">
                <Field>
                  <FieldLabel required className="text-xs font-semibold text-muted-foreground">
                    Policy Name
                  </FieldLabel>
                  <FieldControl>
                    <Input
                      name="policy_name"
                      type="text"
                      required
                      value={formData.policy_name || ""}
                      onChange={(e) => setField("policy_name", e.target.value)}
                      className="bg-card text-xs"
                    />
                  </FieldControl>
                  <div className="flex items-start justify-between gap-2">
                    <FieldError>{fieldErrors.policy_name}</FieldError>
                    <CharacterCounter
                      current={countCodePoints(formData.policy_name || "")}
                      max={MAX_POLICY_EXCEPTION_NAME_CHARS}
                    />
                  </div>
                </Field>

                <Field>
                  <FieldLabel required className="text-xs font-semibold text-muted-foreground">
                    Exception Description
                  </FieldLabel>
                  <FieldControl>
                    <Textarea
                      name="exception_description"
                      dir="auto"
                      rows={3}
                      required
                      value={formData.exception_description || ""}
                      onChange={(e) => setField("exception_description", e.target.value)}
                      className="bg-card text-xs"
                    />
                  </FieldControl>
                  <div className="flex items-start justify-between gap-2">
                    <FieldError>{fieldErrors.exception_description}</FieldError>
                    <CharacterCounter
                      current={countCodePoints(formData.exception_description || "")}
                      max={MAX_POLICY_EXCEPTION_DESC_CHARS}
                    />
                  </div>
                </Field>

                <Field>
                  <FieldLabel required className="text-xs font-semibold text-muted-foreground">
                    Impact Assessment
                  </FieldLabel>
                  <FieldControl>
                    <Textarea
                      name="impact_assessment"
                      dir="auto"
                      rows={3}
                      required
                      value={formData.impact_assessment || ""}
                      onChange={(e) => setField("impact_assessment", e.target.value)}
                      className="bg-card text-xs"
                    />
                  </FieldControl>
                  <div className="flex items-start justify-between gap-2">
                    <FieldError>{fieldErrors.impact_assessment}</FieldError>
                    <CharacterCounter
                      current={countCodePoints(formData.impact_assessment || "")}
                      max={MAX_POLICY_EXCEPTION_IMPACT_CHARS}
                    />
                  </div>
                </Field>
              </div>
            )}

            <div className="flex items-center justify-end gap-3 pt-4 border-t">
              <Link href="/approvals">
                <Button variant="outline" size="sm" type="button">
                  Cancel
                </Button>
              </Link>

              <Button
                type="submit"
                size="sm"
                disabled={resubmitMutation.isPending}
                className="bg-primary text-primary-foreground hover:bg-primary-hover flex items-center gap-1.5"
              >
                <Save className="h-4 w-4" aria-hidden="true" />
                {resubmitMutation.isPending
                  ? "Submitting Revision..."
                  : `Resubmit Draft (Round ${approval.current_revision + 1})`}
              </Button>
            </div>
          </CardContent>
        </Card>
      </form>
    </div>
  );
}
