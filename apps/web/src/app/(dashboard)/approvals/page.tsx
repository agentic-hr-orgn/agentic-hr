"use client";

import React, { useState } from "react";
import Link from "next/link";
import {
  CheckCircle2,
  XCircle,
  Clock,
  AlertTriangle,
  Calendar,
  DollarSign,
  ShieldAlert,
  User,
  Check,
  X,
  RefreshCw,
  Search,
  FileEdit,
  History,
  ArrowRight,
  MessageSquare,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { CharacterCounter } from "@/components/ui/character-counter";
import { Field, FieldControl, FieldError, FieldLabel } from "@/components/ui/field";
import { OfflineBanner } from "@/components/ui/offline-banner";
import { StatePanel } from "@/components/ui/state-panel";
import { Textarea } from "@/components/ui/textarea";
import { useBackendStatus } from "@/hooks/use-backend-status";
import { useFormatters } from "@/hooks/use-formatters";
import { useCurrentUser } from "@/hooks/use-current-user";
import { useHydrated } from "@/hooks/use-hydrated";
import {
  ApprovalItem,
  useApprovals,
  useApproveMutation,
  useRejectMutation,
  useRequestChangesMutation,
} from "@/hooks/use-approvals";
import {
  countCodePoints,
  MAX_APPROVAL_CHANGES_REASON_CHARS,
  MAX_APPROVAL_DECISION_REASON_CHARS,
} from "@/lib/limits";
import { describeApiError, formatApiErrorMessage } from "@/lib/api-errors";
import { isAbortError } from "@/lib/api-request";

interface RevisionSummaryView {
  id?: string;
  revision_number: number;
  submitted_at?: string;
  submitter_name?: string | null;
  decision?: string | null;
  decision_reason?: string | null;
  decider_name?: string | null;
  decided_at?: string | null;
}

export default function ApprovalsPage() {
  const hydrated = useHydrated();
  const { data: currentUser } = useCurrentUser();
  const { isOffline: isBackendOffline } = useBackendStatus();
  const { formatDate, formatDateTime } = useFormatters();
  const [selectedStatus, setSelectedStatus] = useState<string>("all");
  const [selectedApprovalId, setSelectedApprovalId] = useState<string | null>(null);

  // Decision state
  const [decisionMode, setDecisionMode] = useState<"approve" | "changes" | "reject" | null>(null);
  const [decisionReason, setDecisionReason] = useState<string>("");
  const [actionError, setActionError] = useState<string | null>(null);
  const [actionSuccess, setActionSuccess] = useState<string | null>(null);

  const {
    data: approvals = [],
    isLoading,
    error,
    refetch,
    isFetching,
  } = useApprovals(selectedStatus === "all" ? undefined : selectedStatus);

  const approveMutation = useApproveMutation();
  const rejectMutation = useRejectMutation();
  const requestChangesMutation = useRequestChangesMutation();

  const effectiveApprovals = hydrated ? approvals : [];
  const effectiveIsLoading = hydrated ? isLoading : false;
  const effectiveIsFetching = hydrated ? isFetching : false;
  const effectiveError = hydrated ? error : null;

  // Find currently selected approval, default to first in list
  const activeApproval =
    effectiveApprovals.find((a) => a.id === selectedApprovalId) || effectiveApprovals[0] || null;

  // Counts for summary metrics
  const pendingCount = effectiveApprovals.filter((a) => a.status === "pending").length;
  const changesCount = effectiveApprovals.filter((a) => a.status === "changes_requested").length;
  const approvedCount = effectiveApprovals.filter((a) => a.status === "approved").length;
  const rejectedCount = effectiveApprovals.filter((a) => a.status === "rejected").length;

  const isOfflineStandby =
    hydrated &&
    (isBackendOffline || (!!effectiveError && effectiveError.message.startsWith("OFFLINE:")));
  const isHttpAuthOrApiError = hydrated && !!effectiveError && !isOfflineStandby;
  const isOfflineOrError = isOfflineStandby || isHttpAuthOrApiError;
  const cleanErrorMessage = effectiveError ? effectiveError.message.replace(/\.+$/, "") : "";

  const handleApprove = async (id: string) => {
    setActionError(null);
    setActionSuccess(null);
    try {
      await approveMutation.mutateAsync({ id, reason: decisionReason.trim() || undefined });
      setActionSuccess("Request successfully approved and committed to workflow.");
      setDecisionMode(null);
      setDecisionReason("");
    } catch (err: unknown) {
      if (isAbortError(err)) return;
      const desc = describeApiError(err, "Failed to approve request.");
      setActionError(
        desc.code === "MAKER_CHECKER_VIOLATION"
          ? `${desc.title}: ${desc.message} ${desc.action ?? ""}`.trim()
          : formatApiErrorMessage(err, "Failed to approve request.")
      );
    }
  };

  const handleRequestChanges = async (id: string) => {
    if (!decisionReason.trim() || decisionReason.trim().length < 3) {
      setActionError("Correction instructions (minimum 3 characters) are strictly required.");
      return;
    }
    setActionError(null);
    setActionSuccess(null);
    try {
      await requestChangesMutation.mutateAsync({ id, reason: decisionReason.trim() });
      setActionSuccess(
        "Changes successfully requested. Draft returned to requester for correction."
      );
      setDecisionMode(null);
      setDecisionReason("");
    } catch (err: unknown) {
      if (isAbortError(err)) return;
      setActionError(formatApiErrorMessage(err, "Failed to request changes."));
    }
  };

  const handleReject = async (id: string) => {
    if (!decisionReason.trim()) {
      setActionError("A non-empty rejection reason is strictly required.");
      return;
    }
    setActionError(null);
    setActionSuccess(null);
    try {
      await rejectMutation.mutateAsync({ id, reason: decisionReason.trim() });
      setActionSuccess("Request successfully rejected with reason recorded.");
      setDecisionMode(null);
      setDecisionReason("");
    } catch (err: unknown) {
      if (isAbortError(err)) return;
      setActionError(formatApiErrorMessage(err, "Failed to reject request."));
    }
  };

  // Helper to determine if current user has role to decide
  const canDecide = (approval: ApprovalItem): boolean => {
    if (approval.status !== "pending") return false;
    if (!currentUser) return false;
    const userRole = currentUser.role;

    // Self approval check (non-owners cannot approve own request)
    if (approval.requester_id === currentUser.user_id && userRole !== "owner") {
      return false;
    }

    if (approval.approver_role === "owner") return userRole === "owner";
    if (approval.approver_role === "manager") return userRole === "owner" || userRole === "manager";
    if (approval.approver_role === "hr_head") return currentUser.is_hr_head || userRole === "owner";
    if (approval.approver_role === "payroll_admin")
      return currentUser.is_payroll_admin || userRole === "owner";
    return false;
  };

  // Helper to determine if current user can edit and resubmit returned draft
  const canResubmit = (approval: ApprovalItem): boolean => {
    if (approval.status !== "changes_requested") return false;
    if (!currentUser) return false;
    return approval.requester_id === currentUser.user_id || currentUser.role === "owner";
  };

  const humanizeApprovalType = (type: string): string =>
    type
      .split(/[._-]+/)
      .filter(Boolean)
      .map((part) => part.charAt(0).toUpperCase() + part.slice(1))
      .join(" ");

  const getApprovalCardHeading = (item: ApprovalItem): string => {
    switch (item.approval_type) {
      case "leave_request":
        return `${String(item.payload?.leave_type || "Leave")} (${String(item.payload?.days_count || 1)} days)`;
      case "candidate_offer":
        return `Offer: ${String(item.payload?.candidate_name || "Candidate")}`;
      case "payroll_override":
        return `Payroll: ${String(item.payload?.employee_name || "Employee")}`;
      case "policy_exception":
        return `Exception: ${String(item.payload?.policy_name || "Policy")}`;
      case "policy.publish":
        return `Publish: ${String(item.payload?.title || "Policy Document")}`;
      case "leave.exception":
        return `Leave Exception: ${String(item.payload?.employee_name || item.payload?.leave_type_code || "Employee")}`;
      case "attendance.post_lock_edit":
        return `Post-Lock Edit: ${String(item.payload?.employee_name || item.payload?.attendance_date || "Attendance")}`;
      default: {
        const label = humanizeApprovalType(item.approval_type);
        return label ? `${label} Approval` : "Approval Request";
      }
    }
  };

  const getApprovalDetailTitle = (type: string): string => {
    switch (type) {
      case "leave_request":
        return "Employee Leave Approval";
      case "candidate_offer":
        return "Candidate Job Offer Approval";
      case "payroll_override":
        return "Discretionary Payroll Override";
      case "policy_exception":
        return "Corporate Policy Exception";
      case "policy.publish":
        return "Policy Publish Approval";
      case "leave.exception":
        return "HR Leave Exception Approval";
      case "attendance.post_lock_edit":
        return "Post-Lock Attendance Edit Approval";
      default: {
        const label = humanizeApprovalType(type);
        return label ? `${label} Approval` : "Approval Request";
      }
    }
  };

  const getApprovalTypeBadge = (type: string) => {
    switch (type) {
      case "leave_request":
        return (
          <Badge variant="outline" className="border-info/30 bg-info/10 text-info">
            <Calendar className="mr-1 h-3 w-3" /> Leave Request
          </Badge>
        );
      case "candidate_offer":
        return (
          <Badge variant="outline" className="border-info/30 bg-info/10 text-info">
            <User className="mr-1 h-3 w-3" /> Candidate Offer
          </Badge>
        );
      case "payroll_override":
        return (
          <Badge variant="outline" className="border-success/30 bg-success/10 text-success">
            <DollarSign className="mr-1 h-3 w-3" /> Payroll Adjustment
          </Badge>
        );
      case "policy_exception":
        return (
          <Badge variant="outline" className="border-warning/30 bg-warning/10 text-warning">
            <ShieldAlert className="mr-1 h-3 w-3" /> Policy Exception
          </Badge>
        );
      case "policy.publish":
        return (
          <Badge variant="outline" className="border-info/30 bg-info/10 text-info">
            <ShieldAlert className="mr-1 h-3 w-3" aria-hidden="true" /> Policy Publish
          </Badge>
        );
      case "leave.exception":
        return (
          <Badge variant="outline" className="border-warning/30 bg-warning/10 text-warning">
            <Calendar className="mr-1 h-3 w-3" aria-hidden="true" /> Leave Exception
          </Badge>
        );
      case "attendance.post_lock_edit":
        return (
          <Badge variant="outline" className="border-warning/30 bg-warning/10 text-warning">
            <Clock className="mr-1 h-3 w-3" aria-hidden="true" /> Post-Lock Edit
          </Badge>
        );
      default:
        return <Badge variant="outline">{humanizeApprovalType(type) || type}</Badge>;
    }
  };

  const getStatusBadge = (status: string) => {
    switch (status) {
      case "pending":
        return (
          <Badge variant="warning" className="flex items-center gap-1 font-semibold">
            <Clock className="h-3 w-3" /> Pending Review
          </Badge>
        );
      case "changes_requested":
        return (
          <Badge
            variant="outline"
            className="flex items-center gap-1 font-semibold border-warning/30 bg-warning/10 text-warning"
          >
            <AlertTriangle className="h-3 w-3 text-warning" /> Changes Requested
          </Badge>
        );
      case "approved":
        return (
          <Badge variant="success" className="flex items-center gap-1 font-semibold">
            <CheckCircle2 className="h-3 w-3" /> Approved
          </Badge>
        );
      case "rejected":
        return (
          <Badge
            variant="outline"
            className="flex items-center gap-1 font-semibold border-destructive/30 bg-destructive/10 text-destructive"
          >
            <XCircle className="h-3 w-3" /> Rejected
          </Badge>
        );
      default:
        return <Badge>{status}</Badge>;
    }
  };

  return (
    <div className="space-y-6">
      {/* Page Title & Refresh */}
      <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between">
        <div>
          <h1 className="text-2xl font-bold tracking-tight text-foreground">Approvals Inbox</h1>
          <p className="text-sm text-muted-foreground">
            Multi-tenant governance gate with multi-round revision tracking and 3-decision approval
            workflows.
          </p>
        </div>
        <div className="flex items-center gap-2">
          <Button
            variant="outline"
            size="sm"
            onClick={() => refetch()}
            disabled={effectiveIsFetching}
            className="flex items-center gap-1.5"
          >
            <RefreshCw className={`h-4 w-4 ${effectiveIsFetching ? "animate-spin" : ""}`} />
            Refresh
          </Button>
        </div>
      </div>

      {/* Read-Only Standby Banner ONLY when FastAPI is actually offline */}
      {isOfflineStandby && (
        <OfflineBanner
          title="Approvals Inbox Offline"
          onRetry={() => refetch()}
          isRetrying={effectiveIsFetching}
        />
      )}

      {/* Explicit Authentication / Organization / API Error Alert when FastAPI is online */}
      {isHttpAuthOrApiError && (
        <div
          role="alert"
          className="flex flex-col sm:flex-row sm:items-center justify-between gap-3 rounded-medium border border-destructive/30 bg-destructive/10 px-4 py-3 text-xs text-destructive shadow-sm"
        >
          <div className="flex items-start sm:items-center gap-2.5">
            <ShieldAlert className="h-4 w-4 text-destructive flex-shrink-0 mt-0.5 sm:mt-0" />
            <div>
              <span className="font-bold text-destructive mr-1.5">
                Authentication / Organization Required:
              </span>
              <span>{cleanErrorMessage}. Governance decisions are disabled until resolved.</span>
            </div>
          </div>
          <Button
            variant="outline"
            size="sm"
            onClick={() => refetch()}
            disabled={effectiveIsFetching}
            className="text-xs h-7 px-3 border-destructive/30 bg-card text-destructive hover:bg-destructive/15 shrink-0"
          >
            <RefreshCw
              className={`h-3.5 w-3.5 mr-1.5 ${effectiveIsFetching ? "animate-spin" : ""}`}
            />
            Retry
          </Button>
        </div>
      )}

      {/* Summary KPI Badges */}
      <div className="grid grid-cols-1 gap-4 sm:grid-cols-4">
        <Card className="border-l-4 border-l-warning shadow-sm">
          <CardContent className="flex items-center justify-between p-4">
            <div>
              <p className="text-xs font-medium text-muted-foreground uppercase tracking-wider">
                Pending Decision
              </p>
              <h3 className="text-2xl font-bold text-foreground">{pendingCount}</h3>
            </div>
            <div className="rounded-full bg-warning/10 p-2 text-warning">
              <Clock className="h-5 w-5" />
            </div>
          </CardContent>
        </Card>

        <Card className="border-l-4 border-l-warning shadow-sm">
          <CardContent className="flex items-center justify-between p-4">
            <div>
              <p className="text-xs font-medium text-muted-foreground uppercase tracking-wider">
                Changes Requested
              </p>
              <h3 className="text-2xl font-bold text-foreground">{changesCount}</h3>
            </div>
            <div className="rounded-full bg-warning/10 p-2 text-warning">
              <AlertTriangle className="h-5 w-5" />
            </div>
          </CardContent>
        </Card>

        <Card className="border-l-4 border-l-success shadow-sm">
          <CardContent className="flex items-center justify-between p-4">
            <div>
              <p className="text-xs font-medium text-muted-foreground uppercase tracking-wider">
                Approved
              </p>
              <h3 className="text-2xl font-bold text-foreground">{approvedCount}</h3>
            </div>
            <div className="rounded-full bg-success/10 p-2 text-success">
              <CheckCircle2 className="h-5 w-5" />
            </div>
          </CardContent>
        </Card>

        <Card className="border-l-4 border-l-destructive shadow-sm">
          <CardContent className="flex items-center justify-between p-4">
            <div>
              <p className="text-xs font-medium text-muted-foreground uppercase tracking-wider">
                Rejected
              </p>
              <h3 className="text-2xl font-bold text-foreground">{rejectedCount}</h3>
            </div>
            <div className="rounded-full bg-destructive/10 p-2 text-destructive">
              <XCircle className="h-5 w-5" />
            </div>
          </CardContent>
        </Card>
      </div>

      {/* Action Notification Banners */}
      {actionSuccess && (
        <div
          role="status"
          className="flex items-center justify-between rounded-md border border-success/30 bg-success/10 p-4 text-success"
        >
          <div className="flex items-center gap-2">
            <CheckCircle2 className="h-5 w-5 text-success" aria-hidden="true" />
            <span className="text-sm font-medium">{actionSuccess}</span>
          </div>
          <button
            type="button"
            aria-label="Dismiss success message"
            onClick={() => setActionSuccess(null)}
            className="text-success hover:text-success focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring rounded"
          >
            <X className="h-4 w-4" aria-hidden="true" />
          </button>
        </div>
      )}

      {actionError && (
        <div
          role="alert"
          className="flex items-center justify-between rounded-md border border-destructive/30 bg-destructive/10 p-4 text-destructive"
        >
          <div className="flex items-center gap-2">
            <AlertTriangle className="h-5 w-5 text-destructive" aria-hidden="true" />
            <span className="text-sm font-medium">{actionError}</span>
          </div>
          <button
            type="button"
            aria-label="Dismiss error message"
            onClick={() => setActionError(null)}
            className="text-destructive hover:text-destructive focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring rounded"
          >
            <X className="h-4 w-4" aria-hidden="true" />
          </button>
        </div>
      )}

      {/* Main Two-Pane Workflow Layout */}
      <div className="grid grid-cols-1 gap-6 lg:grid-cols-12">
        {/* Left Pane: Filter Tabs & Approvals List */}
        <div className="space-y-4 lg:col-span-5">
          {/* Filter Status Selector */}
          <div className="flex flex-wrap gap-1 rounded-lg border bg-muted/80 p-1 text-xs">
            {[
              { id: "all", label: "All" },
              { id: "pending", label: "Pending" },
              { id: "changes_requested", label: "Changes" },
              { id: "approved", label: "Approved" },
              { id: "rejected", label: "Rejected" },
            ].map((tab) => (
              <button
                key={tab.id}
                onClick={() => setSelectedStatus(tab.id)}
                className={`rounded-md px-3 py-1.5 font-medium transition-colors ${
                  selectedStatus === tab.id
                    ? "bg-card text-foreground shadow-sm border border-border"
                    : "text-muted-foreground hover:text-foreground"
                }`}
              >
                {tab.label}
              </button>
            ))}
          </div>

          {/* List Cards */}
          <div
            tabIndex={0}
            role="region"
            aria-label="Approval requests list"
            className="space-y-2.5 max-h-[700px] overflow-y-auto pr-1 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring rounded-small"
          >
            {effectiveIsLoading ? (
              <div className="space-y-2.5 animate-pulse" aria-busy="true">
                {Array.from({ length: 3 }).map((_, idx) => (
                  <div key={idx} className="h-24 rounded-lg border border-border bg-muted" />
                ))}
              </div>
            ) : isOfflineStandby ? (
              <StatePanel
                variant="offline"
                title="Governance Inbox Unavailable"
                actionLabel="Retry Connection"
                onAction={() => refetch()}
                actionLoading={effectiveIsFetching}
              />
            ) : isHttpAuthOrApiError ? (
              <div className="rounded-lg border border-destructive/30 bg-destructive/10 p-8 text-center">
                <ShieldAlert className="mx-auto h-8 w-8 text-destructive" />
                <p className="mt-2 text-sm font-semibold text-foreground">
                  Authentication / Organization Required
                </p>
                <p className="mt-1 text-xs text-destructive">{cleanErrorMessage}.</p>
                <Button
                  variant="outline"
                  size="sm"
                  onClick={() => refetch()}
                  disabled={effectiveIsFetching}
                  className="mt-4"
                >
                  <RefreshCw
                    className={`h-3.5 w-3.5 mr-1.5 ${effectiveIsFetching ? "animate-spin" : ""}`}
                  />
                  Retry
                </Button>
              </div>
            ) : effectiveApprovals.length === 0 ? (
              <div className="rounded-lg border border-dashed p-8 text-center">
                <Clock className="mx-auto h-8 w-8 text-muted-foreground/60" />
                <p className="mt-2 text-sm font-medium text-muted-foreground">
                  No approval requests found
                </p>
                <p className="text-xs text-muted-foreground">
                  Requests matching this filter will appear here.
                </p>
              </div>
            ) : (
              effectiveApprovals.map((item) => {
                const isSelected = activeApproval?.id === item.id;
                return (
                  <div
                    key={item.id}
                    onClick={() => {
                      setSelectedApprovalId(item.id);
                      setDecisionMode(null);
                      setDecisionReason("");
                      setActionError(null);
                      setActionSuccess(null);
                    }}
                    className={`cursor-pointer rounded-lg border p-4 transition-all ${
                      isSelected
                        ? "border-primary bg-primary/5 shadow-sm"
                        : "border-border bg-card hover:border-input hover:bg-muted/50"
                    }`}
                  >
                    <div className="flex items-start justify-between gap-2">
                      <div>
                        {getApprovalTypeBadge(item.approval_type)}
                        <h4 className="mt-2 font-semibold text-foreground text-sm">
                          {getApprovalCardHeading(item)}
                        </h4>
                      </div>
                      <div className="flex flex-col items-end gap-1">
                        {getStatusBadge(item.status)}
                        <span className="text-[11px] font-semibold text-muted-foreground bg-muted px-1.5 py-0.5 rounded">
                          Rev {item.current_revision}
                        </span>
                      </div>
                    </div>

                    <div className="mt-3 flex items-center justify-between text-xs text-muted-foreground">
                      <span>By: {item.requester_name || item.requester_email || "System"}</span>
                      <span>{formatDate(item.created_at)}</span>
                    </div>
                  </div>
                );
              })
            )}
          </div>
        </div>

        {/* Right Pane: Selected Approval Detail & 3-Decision Actions */}
        <div className="lg:col-span-7">
          {activeApproval ? (
            <div className="space-y-4">
              <Card className="border border-border shadow-sm">
                <CardHeader className="border-b bg-muted/50 pb-4">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex items-center gap-2">
                      {getApprovalTypeBadge(activeApproval.approval_type)}
                      {getStatusBadge(activeApproval.status)}
                      <Badge variant="outline" className="bg-card text-muted-foreground">
                        Round {activeApproval.current_revision}
                      </Badge>
                    </div>
                    <div className="text-xs text-muted-foreground">
                      ID: <span className="font-mono">{activeApproval.id.slice(0, 8)}</span>
                    </div>
                  </div>
                  <CardTitle className="mt-2 text-xl text-foreground">
                    {getApprovalDetailTitle(activeApproval.approval_type)}
                  </CardTitle>
                  <CardDescription>
                    Submitted on {formatDateTime(activeApproval.created_at)} by{" "}
                    <span className="font-medium text-muted-foreground">
                      {activeApproval.requester_name || activeApproval.requester_email}
                    </span>
                  </CardDescription>
                </CardHeader>

                <CardContent className="space-y-6 pt-5">
                  {/* Alert Banner if Changes Requested */}
                  {activeApproval.status === "changes_requested" && (
                    <div className="rounded-lg border border-warning/30 bg-warning/10 p-4 text-warning">
                      <div className="flex items-start gap-3">
                        <AlertTriangle className="h-5 w-5 text-warning mt-0.5 flex-shrink-0" />
                        <div className="space-y-2 flex-grow">
                          <h4 className="font-semibold text-sm text-warning">
                            Corrections Requested by {activeApproval.decider_name || "Approver"}
                          </h4>
                          <p className="text-xs text-warning whitespace-pre-wrap bg-card/80 p-2.5 rounded border border-warning/30">
                            {activeApproval.decision_reason ||
                              "Please review and revise the submitted information."}
                          </p>

                          {/* CTA for requester to edit & resubmit */}
                          {canResubmit(activeApproval) && (
                            <div className="pt-2">
                              <Link href={`/approvals/${activeApproval.id}/correct`}>
                                <Button
                                  size="sm"
                                  className="bg-primary text-primary-foreground hover:bg-primary-hover flex items-center gap-1.5"
                                >
                                  <FileEdit className="h-4 w-4" />
                                  Edit & Resubmit Draft (Rev {activeApproval.current_revision + 1})
                                  <ArrowRight className="h-3.5 w-3.5" />
                                </Button>
                              </Link>
                            </div>
                          )}
                        </div>
                      </div>
                    </div>
                  )}

                  {/* Domain Payload Viewer */}
                  <div>
                    <h4 className="text-xs font-semibold uppercase tracking-wider text-muted-foreground mb-3">
                      Current Request Details (Round {activeApproval.current_revision})
                    </h4>
                    <div className="rounded-lg border border-border bg-muted/50 p-4 space-y-3">
                      {activeApproval.approval_type === "leave_request" && (
                        <div className="grid grid-cols-2 gap-4 text-sm">
                          <div>
                            <span className="text-xs text-muted-foreground">Leave Type:</span>
                            <p className="font-medium text-foreground capitalize">
                              {String(activeApproval.payload?.leave_type ?? "")}
                            </p>
                          </div>
                          <div>
                            <span className="text-xs text-muted-foreground">Duration:</span>
                            <p className="font-medium text-foreground">
                              {String(activeApproval.payload?.days_count ?? "")} business days
                            </p>
                          </div>
                          <div>
                            <span className="text-xs text-muted-foreground">Start Date:</span>
                            <p className="font-medium text-foreground">
                              {String(activeApproval.payload?.start_date ?? "")}
                            </p>
                          </div>
                          <div>
                            <span className="text-xs text-muted-foreground">End Date:</span>
                            <p className="font-medium text-foreground">
                              {String(activeApproval.payload?.end_date ?? "")}
                            </p>
                          </div>
                          <div className="col-span-2">
                            <span className="text-xs text-muted-foreground">Reason / Details:</span>
                            <p className="font-medium text-foreground mt-1">
                              {String(activeApproval.payload?.reason ?? "")}
                            </p>
                          </div>
                        </div>
                      )}

                      {activeApproval.approval_type === "candidate_offer" && (
                        <div className="grid grid-cols-2 gap-4 text-sm">
                          <div>
                            <span className="text-xs text-muted-foreground">Candidate Name:</span>
                            <p className="font-medium text-foreground">
                              {String(activeApproval.payload?.candidate_name ?? "")}
                            </p>
                          </div>
                          <div>
                            <span className="text-xs text-muted-foreground">Target Position:</span>
                            <p className="font-medium text-foreground">
                              {String(activeApproval.payload?.position ?? "")}
                            </p>
                          </div>
                          <div>
                            <span className="text-xs text-muted-foreground">Candidate Email:</span>
                            <p className="font-medium text-foreground">
                              {String(activeApproval.payload?.candidate_email ?? "")}
                            </p>
                          </div>
                          <div>
                            <span className="text-xs text-muted-foreground">
                              Offered Monthly Salary:
                            </span>
                            <p className="font-medium text-foreground font-semibold text-primary">
                              PKR{" "}
                              {Number(
                                activeApproval.payload?.offered_salary_pkr || 0
                              ).toLocaleString()}
                            </p>
                          </div>
                          <div>
                            <span className="text-xs text-muted-foreground">
                              Anticipated Joining Date:
                            </span>
                            <p className="font-medium text-foreground">
                              {String(activeApproval.payload?.start_date ?? "")}
                            </p>
                          </div>
                        </div>
                      )}

                      {activeApproval.approval_type === "payroll_override" && (
                        <div className="grid grid-cols-2 gap-4 text-sm">
                          <div>
                            <span className="text-xs text-muted-foreground">Target Employee:</span>
                            <p className="font-medium text-foreground">
                              {String(activeApproval.payload?.employee_name ?? "")}
                            </p>
                          </div>
                          <div>
                            <span className="text-xs text-muted-foreground">Employee ID:</span>
                            <p className="font-medium text-foreground font-mono">
                              {String(activeApproval.payload?.employee_id ?? "")}
                            </p>
                          </div>
                          <div>
                            <span className="text-xs text-muted-foreground">
                              Discretionary Bonus:
                            </span>
                            <p className="font-medium text-success font-semibold">
                              + PKR{" "}
                              {Number(activeApproval.payload?.bonus_pkr || 0).toLocaleString()}
                            </p>
                          </div>
                          <div>
                            <span className="text-xs text-muted-foreground">Deduction:</span>
                            <p className="font-medium text-destructive font-semibold">
                              - PKR{" "}
                              {Number(activeApproval.payload?.deduction_pkr || 0).toLocaleString()}
                            </p>
                          </div>
                          <div className="col-span-2">
                            <span className="text-xs text-muted-foreground">
                              Calculated Net Adjustment:
                            </span>
                            <p className="font-medium text-primary font-bold">
                              {Number(activeApproval.payload?.net_adjustment_pkr || 0) >= 0
                                ? "+"
                                : ""}
                              PKR{" "}
                              {Number(
                                activeApproval.payload?.net_adjustment_pkr || 0
                              ).toLocaleString()}
                            </p>
                          </div>
                          <div className="col-span-2">
                            <span className="text-xs text-muted-foreground">
                              Audit Justification:
                            </span>
                            <p className="font-medium text-foreground mt-1">
                              {String(activeApproval.payload?.justification ?? "")}
                            </p>
                          </div>
                        </div>
                      )}

                      {activeApproval.approval_type === "policy_exception" && (
                        <div className="space-y-3 text-sm">
                          <div>
                            <span className="text-xs text-muted-foreground">Policy Name:</span>
                            <p className="font-medium text-foreground">
                              {String(activeApproval.payload?.policy_name ?? "")}
                            </p>
                          </div>
                          <div>
                            <span className="text-xs text-muted-foreground">
                              Exception Description:
                            </span>
                            <p className="font-medium text-foreground mt-1">
                              {String(activeApproval.payload?.exception_description ?? "")}
                            </p>
                          </div>
                          <div>
                            <span className="text-xs text-muted-foreground">
                              Impact Assessment:
                            </span>
                            <p className="font-medium text-foreground mt-1">
                              {String(activeApproval.payload?.impact_assessment ?? "")}
                            </p>
                          </div>
                        </div>
                      )}

                      {activeApproval.approval_type === "policy.publish" && (
                        <div className="grid grid-cols-2 gap-4 text-sm">
                          <div>
                            <span className="text-xs text-muted-foreground">Policy Title:</span>
                            <p className="font-medium text-foreground">
                              {String(activeApproval.payload?.title ?? "Policy Document")}
                            </p>
                          </div>
                          <div>
                            <span className="text-xs text-muted-foreground">Version:</span>
                            <p className="font-medium text-foreground">
                              v{String(activeApproval.payload?.version ?? 1)}
                            </p>
                          </div>
                          <div>
                            <span className="text-xs text-muted-foreground">Visibility:</span>
                            <p className="font-medium text-foreground capitalize">
                              {String(activeApproval.payload?.visibility ?? "")}
                            </p>
                          </div>
                          <div>
                            <span className="text-xs text-muted-foreground">Chunks Indexed:</span>
                            <p className="font-medium text-foreground">
                              {String(activeApproval.payload?.chunk_count ?? 0)}
                            </p>
                          </div>
                        </div>
                      )}

                      {activeApproval.approval_type === "leave.exception" && (
                        <div className="grid grid-cols-2 gap-4 text-sm">
                          <div>
                            <span className="text-xs text-muted-foreground">Employee:</span>
                            <p className="font-medium text-foreground">
                              {String(activeApproval.payload?.employee_name ?? "")}
                            </p>
                          </div>
                          <div>
                            <span className="text-xs text-muted-foreground">Leave Type:</span>
                            <p className="font-medium text-foreground uppercase">
                              {String(activeApproval.payload?.leave_type_code ?? "")}
                            </p>
                          </div>
                          <div>
                            <span className="text-xs text-muted-foreground">Date Range:</span>
                            <p className="font-medium text-foreground">
                              {String(activeApproval.payload?.start_date ?? "")} &rarr;{" "}
                              {String(activeApproval.payload?.end_date ?? "")}
                            </p>
                          </div>
                          <div>
                            <span className="text-xs text-muted-foreground">Working Days:</span>
                            <p className="font-medium text-foreground">
                              {String(activeApproval.payload?.working_days ?? "")}
                            </p>
                          </div>
                          <div className="col-span-2">
                            <span className="text-xs text-muted-foreground">Justification:</span>
                            <p className="font-medium text-foreground mt-1">
                              {String(activeApproval.payload?.justification ?? "")}
                            </p>
                          </div>
                        </div>
                      )}

                      {activeApproval.approval_type === "attendance.post_lock_edit" && (
                        <div className="grid grid-cols-2 gap-4 text-sm">
                          <div>
                            <span className="text-xs text-muted-foreground">Employee:</span>
                            <p className="font-medium text-foreground">
                              {String(activeApproval.payload?.employee_name ?? "")}
                            </p>
                          </div>
                          <div>
                            <span className="text-xs text-muted-foreground">Attendance Date:</span>
                            <p className="font-medium text-foreground">
                              {String(activeApproval.payload?.attendance_date ?? "")}
                            </p>
                          </div>
                          <div>
                            <span className="text-xs text-muted-foreground">Status Change:</span>
                            <p className="font-medium text-foreground">
                              {String(activeApproval.payload?.previous_status ?? "NONE")} &rarr;{" "}
                              {String(activeApproval.payload?.new_status ?? "")}
                            </p>
                          </div>
                          <div>
                            <span className="text-xs text-muted-foreground">Locked Month:</span>
                            <p className="font-medium text-foreground">
                              {String(activeApproval.payload?.year_month ?? "")}
                            </p>
                          </div>
                          <div className="col-span-2">
                            <span className="text-xs text-muted-foreground">Reason:</span>
                            <p className="font-medium text-foreground mt-1">
                              {String(activeApproval.payload?.reason ?? "")}
                            </p>
                          </div>
                        </div>
                      )}
                    </div>
                  </div>

                  {/* Revision & Decision History Timeline */}
                  <div>
                    <div className="flex items-center gap-1.5 text-xs font-semibold uppercase tracking-wider text-muted-foreground mb-3">
                      <History className="h-3.5 w-3.5" />
                      Revision & Decision History ({activeApproval.revisions?.length || 1} Round
                      {activeApproval.revisions?.length === 1 ? "" : "s"})
                    </div>
                    <div className="space-y-3">
                      {(activeApproval.revisions && activeApproval.revisions.length > 0
                        ? activeApproval.revisions
                        : [
                            {
                              id: activeApproval.id,
                              revision_number: 1,
                              submitted_at: activeApproval.created_at,
                              submitter_name: activeApproval.requester_name,
                              decision: activeApproval.status,
                              decision_reason: activeApproval.decision_reason,
                              decider_name: activeApproval.decider_name,
                              decided_at: activeApproval.decided_at,
                            },
                          ]
                      ).map((rev: RevisionSummaryView) => (
                        <div
                          key={rev.id || rev.revision_number}
                          className="rounded-lg border border-border bg-card p-3 text-xs space-y-1.5 shadow-xs"
                        >
                          <div className="flex items-center justify-between">
                            <span className="font-bold text-foreground">
                              Round {rev.revision_number}
                            </span>
                            <span className="text-muted-foreground">
                              {formatDateTime(rev.submitted_at || activeApproval.created_at)}
                            </span>
                          </div>
                          <div className="text-muted-foreground">
                            Submitted by:{" "}
                            <span className="font-medium text-foreground">
                              {rev.submitter_name || activeApproval.requester_name || "Requester"}
                            </span>
                          </div>
                          {rev.decision && (
                            <div className="mt-2 rounded bg-muted p-2 border border-border">
                              <div className="flex items-center justify-between">
                                <span className="font-semibold text-muted-foreground capitalize">
                                  Outcome: {rev.decision.replace("_", " ")}
                                </span>
                                <span className="text-muted-foreground">
                                  {rev.decided_at ? formatDateTime(rev.decided_at) : ""}
                                </span>
                              </div>
                              {rev.decider_name && (
                                <p className="text-muted-foreground mt-0.5">
                                  By: {rev.decider_name}
                                </p>
                              )}
                              {rev.decision_reason && (
                                <p className="text-muted-foreground mt-1 italic font-sans bg-card p-1.5 rounded border border-border">
                                  &ldquo;{rev.decision_reason}&rdquo;
                                </p>
                              )}
                            </div>
                          )}
                        </div>
                      ))}
                    </div>
                  </div>

                  {/* 3-Decision Approver Controls (Only shown for pending requests) */}
                  {activeApproval.status === "pending" && (
                    <div className="rounded-lg border border-border bg-card p-5 space-y-4 shadow-sm">
                      <div className="flex items-center justify-between">
                        <h4 className="font-semibold text-sm text-foreground">
                          Approver Governance Decision
                        </h4>
                        <span className="text-xs text-muted-foreground">
                          Required Role:{" "}
                          <Badge variant="outline" className="font-mono uppercase">
                            {activeApproval.approver_role}
                          </Badge>
                        </span>
                      </div>

                      {canDecide(activeApproval) ? (
                        <>
                          {activeApproval.requester_id === currentUser?.user_id &&
                            currentUser?.role === "owner" && (
                              <div className="rounded-small border border-warning/30 bg-warning/10 px-3 py-2 text-[11px] text-warning">
                                <strong>Maker-Checker Note:</strong> You submitted this request. If
                                Maker-Checker enforcement is enabled under{" "}
                                <Link href="/settings" className="underline font-semibold">
                                  Settings &rarr; Security
                                </Link>
                                , attempting to decide it returns{" "}
                                <code className="font-mono">MAKER_CHECKER_VIOLATION</code>.
                              </div>
                            )}
                          {/* 3 Decision Choice Buttons */}
                          <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
                            <Button
                              disabled={isOfflineOrError}
                              onClick={() => {
                                setDecisionMode("approve");
                                setDecisionReason("");
                              }}
                              className={`flex items-center justify-center gap-1.5 ${
                                decisionMode === "approve"
                                  ? "bg-success text-success-foreground"
                                  : "bg-success text-success-foreground hover:bg-success/90"
                              }`}
                            >
                              <Check className="h-4 w-4" />
                              Approve
                            </Button>

                            <Button
                              disabled={isOfflineOrError}
                              onClick={() => {
                                setDecisionMode("changes");
                                setDecisionReason("");
                              }}
                              className={`flex items-center justify-center gap-1.5 ${
                                decisionMode === "changes"
                                  ? "bg-warning text-warning-foreground"
                                  : "bg-warning text-warning-foreground hover:bg-warning/90"
                              }`}
                            >
                              <MessageSquare className="h-4 w-4" />
                              Request Changes
                            </Button>

                            <Button
                              disabled={isOfflineOrError}
                              onClick={() => {
                                setDecisionMode("reject");
                                setDecisionReason("");
                              }}
                              className={`flex items-center justify-center gap-1.5 ${
                                decisionMode === "reject"
                                  ? "bg-destructive text-destructive-foreground"
                                  : "bg-destructive text-destructive-foreground hover:bg-destructive/90"
                              }`}
                            >
                              <X className="h-4 w-4" />
                              Reject
                            </Button>
                          </div>

                          {/* Decision Form Prompt */}
                          {decisionMode && (
                            <form
                              noValidate
                              onSubmit={(e) => {
                                e.preventDefault();
                                const maxLen =
                                  decisionMode === "changes"
                                    ? MAX_APPROVAL_CHANGES_REASON_CHARS
                                    : MAX_APPROVAL_DECISION_REASON_CHARS;
                                if (countCodePoints(decisionReason) > maxLen) return;
                                if (decisionMode === "approve") {
                                  handleApprove(activeApproval.id);
                                } else if (decisionMode === "changes" && decisionReason.trim()) {
                                  handleRequestChanges(activeApproval.id);
                                } else if (decisionMode === "reject" && decisionReason.trim()) {
                                  handleReject(activeApproval.id);
                                }
                              }}
                              className="rounded-md border p-4 bg-muted space-y-3"
                            >
                              <Field className="gap-1.5">
                                <FieldLabel
                                  required={decisionMode !== "approve"}
                                  className="text-xs font-semibold text-muted-foreground"
                                >
                                  {decisionMode === "approve" && "Approval Remarks (Optional):"}
                                  {decisionMode === "changes" &&
                                    "Correction Instructions (Required):"}
                                  {decisionMode === "reject" && "Rejection Reason (Required):"}
                                </FieldLabel>

                                <FieldControl>
                                  <Textarea
                                    dir="auto"
                                    required={decisionMode !== "approve"}
                                    value={decisionReason}
                                    onChange={(e) => setDecisionReason(e.target.value)}
                                    placeholder={
                                      decisionMode === "approve"
                                        ? "Add optional comments for the applicant..."
                                        : decisionMode === "changes"
                                          ? "Specify what changes or corrections must be made before this can be approved..."
                                          : "Explain why this request is being permanently rejected..."
                                    }
                                    rows={3}
                                    className="bg-card p-2.5 text-xs text-foreground"
                                  />
                                </FieldControl>
                                <div className="flex items-start justify-between gap-2">
                                  <FieldError announce="assertive">
                                    {countCodePoints(decisionReason) >
                                    (decisionMode === "changes"
                                      ? MAX_APPROVAL_CHANGES_REASON_CHARS
                                      : MAX_APPROVAL_DECISION_REASON_CHARS)
                                      ? `Remarks must be at most ${(decisionMode === "changes"
                                          ? MAX_APPROVAL_CHANGES_REASON_CHARS
                                          : MAX_APPROVAL_DECISION_REASON_CHARS
                                        ).toLocaleString("en-US")} characters.`
                                      : null}
                                  </FieldError>
                                  <CharacterCounter
                                    current={countCodePoints(decisionReason)}
                                    max={
                                      decisionMode === "changes"
                                        ? MAX_APPROVAL_CHANGES_REASON_CHARS
                                        : MAX_APPROVAL_DECISION_REASON_CHARS
                                    }
                                  />
                                </div>
                              </Field>

                              <div className="flex justify-end gap-2">
                                <Button
                                  type="button"
                                  variant="outline"
                                  size="sm"
                                  onClick={() => {
                                    setDecisionMode(null);
                                    setDecisionReason("");
                                  }}
                                >
                                  Cancel
                                </Button>

                                {decisionMode === "approve" && (
                                  <Button
                                    type="submit"
                                    size="sm"
                                    disabled={
                                      approveMutation.isPending ||
                                      countCodePoints(decisionReason) >
                                        MAX_APPROVAL_DECISION_REASON_CHARS
                                    }
                                    className="bg-success text-success-foreground hover:bg-success/90"
                                  >
                                    Confirm Approval
                                  </Button>
                                )}

                                {decisionMode === "changes" && (
                                  <Button
                                    type="submit"
                                    size="sm"
                                    disabled={
                                      requestChangesMutation.isPending ||
                                      !decisionReason.trim() ||
                                      countCodePoints(decisionReason) >
                                        MAX_APPROVAL_CHANGES_REASON_CHARS
                                    }
                                    className="bg-warning text-warning-foreground hover:bg-warning/90"
                                  >
                                    Submit Change Request
                                  </Button>
                                )}

                                {decisionMode === "reject" && (
                                  <Button
                                    type="submit"
                                    size="sm"
                                    disabled={
                                      rejectMutation.isPending ||
                                      !decisionReason.trim() ||
                                      countCodePoints(decisionReason) >
                                        MAX_APPROVAL_DECISION_REASON_CHARS
                                    }
                                    className="bg-destructive text-destructive-foreground hover:bg-destructive/90"
                                  >
                                    Confirm Permanent Rejection
                                  </Button>
                                )}
                              </div>
                            </form>
                          )}
                        </>
                      ) : (
                        <div className="rounded border border-dashed border-border bg-muted/50 p-4 text-center text-xs text-muted-foreground">
                          {activeApproval.requester_id === currentUser?.user_id &&
                          currentUser?.role !== "owner"
                            ? "Anti-Self-Approval Rule: You submitted this request and cannot review your own submission."
                            : `Review requires '${activeApproval.approver_role}' role or elevated permission.`}
                        </div>
                      )}
                    </div>
                  )}
                </CardContent>
              </Card>
            </div>
          ) : (
            <div className="flex h-64 items-center justify-center rounded-lg border border-dashed p-8 text-center text-muted-foreground">
              Select an approval request from the left inbox to view details.
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
