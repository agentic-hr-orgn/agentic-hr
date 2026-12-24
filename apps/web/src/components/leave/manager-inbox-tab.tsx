"use client";

import React, { useState } from "react";
import { AlertTriangle, CheckCircle2, Inbox, XCircle } from "lucide-react";
import type { LeaveRequestResponse } from "@agentic-hr/contracts";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { CharacterCounter } from "@/components/ui/character-counter";
import { Field, FieldControl, FieldError, FieldLabel } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import {
  CalendarSyncBadge,
  LeaveStatusBadge,
  PolicyCheckBadge,
  RetryCalendarSyncDialogButton,
  extractRuleReasons,
  formatDays,
} from "@/components/leave/leave-status-badges";
import { useDecideLeaveRequest } from "@/hooks/use-leave";
import { formatApiErrorMessage } from "@/lib/api-errors";
import { isAbortError } from "@/lib/api-request";
import { countCodePoints, MAX_LEAVE_DECISION_NOTE_CHARS } from "@/lib/limits";
import { useToastStore } from "@/stores/toast-store";

interface ManagerInboxTabProps {
  requests: LeaveRequestResponse[];
  isLoading: boolean;
  isOffline: boolean;
}

export function ManagerInboxTab({ requests, isLoading, isOffline }: ManagerInboxTabProps) {
  const [notesById, setNotesById] = useState<Record<string, string>>({});
  const [pendingId, setPendingId] = useState<string | null>(null);
  const decideMutation = useDecideLeaveRequest();
  const pushToast = useToastStore((s) => s.pushToast);

  const handleDecision = async (req: LeaveRequestResponse, decision: "approved" | "rejected") => {
    if (decideMutation.isPending || isOffline) return;
    const noteVal = (notesById[req.id] || "").trim();
    if (countCodePoints(noteVal) > MAX_LEAVE_DECISION_NOTE_CHARS) {
      pushToast({
        variant: "error",
        title: "Decision Note Too Long",
        description: `Decision note must be at most ${MAX_LEAVE_DECISION_NOTE_CHARS.toLocaleString("en-US")} characters.`,
      });
      return;
    }
    setPendingId(req.id);
    try {
      const updated = await decideMutation.mutateAsync({
        requestId: req.id,
        payload: {
          decision,
          ...(noteVal ? { note: noteVal } : {}),
        },
      });
      pushToast({
        variant: "success",
        title: decision === "approved" ? "Leave Request Approved" : "Leave Request Rejected",
        description: `${updated.employee_name}'s ${updated.leave_type_name} (${updated.start_date}) is now '${updated.status}'.`,
      });
    } catch (err: unknown) {
      if (isAbortError(err)) return;
      const msg = formatApiErrorMessage(err, "Failed to record decision.");
      pushToast({ variant: "error", title: "Decision Failed", description: msg });
    } finally {
      setPendingId(null);
    }
  };

  return (
    <Card className="border border-border bg-card shadow-sm">
      <CardHeader>
        <div className="flex items-center gap-2">
          <Inbox className="h-4 w-4 text-primary" aria-hidden="true" />
          <CardTitle className="text-base text-foreground">
            Manager Approval Inbox ({requests.length})
          </CardTitle>
        </div>
        <CardDescription className="text-xs text-muted-foreground">
          Review pending team leave requests, inspect highlighted policy violations or coverage
          warnings, and approve or reject with an audit note.
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-4">
        {isLoading ? (
          <p className="py-8 text-center text-xs text-muted-foreground">
            Loading manager approval inbox...
          </p>
        ) : requests.length === 0 ? (
          <div className="rounded-medium border border-dashed border-border bg-background px-4 py-8 text-center text-xs text-muted-foreground">
            No pending leave requests in your inbox.
          </div>
        ) : (
          <div className="space-y-4">
            {requests.map((req) => {
              const allReasons = extractRuleReasons(req.policy_check_reasons);
              const violations = allReasons.filter(
                (r) => r.status === "VIOLATION" || r.status === "BLOCKED"
              );
              const isBusy = decideMutation.isPending && pendingId === req.id;

              return (
                <div
                  key={req.id}
                  className={`rounded-medium border p-4 space-y-3 ${
                    violations.length > 0
                      ? "border-warning/30 bg-warning/10"
                      : "border-border bg-background"
                  }`}
                >
                  <div className="flex flex-wrap items-start justify-between gap-3">
                    <div className="space-y-1">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="text-sm font-bold text-foreground">
                          {req.employee_name}
                        </span>
                        {req.department_name && (
                          <span className="rounded bg-card border border-border px-2 py-0.5 text-[11px] font-medium text-muted-foreground">
                            {req.department_name}
                          </span>
                        )}
                        <LeaveStatusBadge status={req.status} />
                        <PolicyCheckBadge status={req.policy_check_status} />
                        <CalendarSyncBadge status={req.calendar_sync} />
                        <RetryCalendarSyncDialogButton request={req} isOffline={isOffline} />
                      </div>
                      <p className="text-xs text-foreground font-semibold">
                        {req.leave_type_name} &bull; {req.start_date} to {req.end_date} (
                        {formatDays(req.working_days)} working day(s))
                      </p>
                      <p className="text-xs text-muted-foreground">{req.reason}</p>
                    </div>
                  </div>

                  {violations.length > 0 && (
                    <div className="rounded-small border border-warning/30 bg-warning/10 p-2.5 space-y-1">
                      <p className="text-[11px] font-bold text-warning flex items-center gap-1.5">
                        <AlertTriangle className="h-3.5 w-3.5 text-warning" aria-hidden="true" />
                        Highlighted Policy Violations (Requires HR Exception):
                      </p>
                      <ul className="space-y-1 text-[11px] text-warning list-disc pl-5">
                        {violations.map((v, i) => (
                          <li key={`${v.rule}-${i}`}>
                            <span className="font-semibold">{v.code}:</span> {v.message}
                          </li>
                        ))}
                      </ul>
                    </div>
                  )}

                  <div className="flex flex-col sm:flex-row sm:items-start gap-2 pt-1">
                    <Field controlId={`note-${req.id}`} className="flex-1 gap-1">
                      <FieldLabel className="sr-only">
                        Decision note for {req.employee_name}
                      </FieldLabel>
                      <FieldControl>
                        <Input
                          type="text"
                          dir="auto"
                          value={notesById[req.id] ?? ""}
                          onChange={(e) =>
                            setNotesById((prev) => ({ ...prev, [req.id]: e.target.value }))
                          }
                          placeholder="Optional approval / rejection note..."
                          disabled={decideMutation.isPending || isOffline}
                          className="h-8 bg-card px-3 py-1.5 text-xs text-foreground"
                        />
                      </FieldControl>
                      <div className="flex items-center justify-between gap-2">
                        <FieldError announce="assertive">
                          {countCodePoints(notesById[req.id] ?? "") > MAX_LEAVE_DECISION_NOTE_CHARS
                            ? `Note must be at most ${MAX_LEAVE_DECISION_NOTE_CHARS.toLocaleString("en-US")} characters.`
                            : null}
                        </FieldError>
                        <CharacterCounter
                          current={countCodePoints(notesById[req.id] ?? "")}
                          max={MAX_LEAVE_DECISION_NOTE_CHARS}
                        />
                      </div>
                    </Field>
                    <div className="flex items-center gap-2 shrink-0">
                      <Button
                        type="button"
                        size="sm"
                        disabled={
                          decideMutation.isPending ||
                          isOffline ||
                          countCodePoints(notesById[req.id] ?? "") > MAX_LEAVE_DECISION_NOTE_CHARS
                        }
                        onClick={() => void handleDecision(req, "approved")}
                        className="bg-success hover:bg-success/90 text-success-foreground text-xs inline-flex items-center gap-1"
                      >
                        <CheckCircle2 className="h-3.5 w-3.5" aria-hidden="true" />
                        {isBusy ? "Saving..." : "Approve"}
                      </Button>
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        disabled={
                          decideMutation.isPending ||
                          isOffline ||
                          countCodePoints(notesById[req.id] ?? "") > MAX_LEAVE_DECISION_NOTE_CHARS
                        }
                        onClick={() => void handleDecision(req, "rejected")}
                        className="text-destructive border-destructive/30 hover:bg-destructive/10 text-xs inline-flex items-center gap-1"
                      >
                        <XCircle className="h-3.5 w-3.5" aria-hidden="true" />
                        Reject
                      </Button>
                    </div>
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </CardContent>
    </Card>
  );
}
