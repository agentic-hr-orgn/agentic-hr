"use client";

import React, { useState } from "react";
import {
  AlertTriangle,
  CalendarCheck2,
  CalendarClock,
  CalendarMinus,
  RefreshCw,
} from "lucide-react";
import type { LeaveRequestResponse } from "@agentic-hr/contracts";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { useAccess } from "@/hooks/use-access";
import type { AuthenticatedUserContext } from "@/hooks/use-current-user";
import { useRetryLeaveCalendarSync } from "@/hooks/use-leave";
import { describeApiError } from "@/lib/api-errors";
import { isAbortError } from "@/lib/api-request";
import { useToastStore } from "@/stores/toast-store";

export interface ParsedRuleReason {
  rule: string;
  status: string;
  code: string;
  message: string;
}

export function canApproveLeave(user: AuthenticatedUserContext | null | undefined): boolean {
  if (!user) return false;
  const role = (user.role || "").toLowerCase();
  return role === "owner" || role === "manager" || user.is_hr_head === true;
}

export function canManageLeave(user: AuthenticatedUserContext | null | undefined): boolean {
  if (!user) return false;
  const role = (user.role || "").toLowerCase();
  return role === "owner" || user.is_hr_head === true;
}

export function toNumericDays(val: number | string | null | undefined): number {
  if (val === null || val === undefined || val === "") return 0;
  const parsed = typeof val === "number" ? val : Number(val);
  return Number.isFinite(parsed) ? parsed : 0;
}

export function formatDays(val: number | string | null | undefined): string {
  const n = toNumericDays(val);
  const rounded = Math.round(n * 100) / 100;
  if (Number.isInteger(rounded)) return String(rounded);
  return rounded.toFixed(2).replace(/0$/, "");
}

export function extractRuleReasons(raw: unknown): ParsedRuleReason[] {
  if (!Array.isArray(raw)) return [];
  return raw
    .filter((item): item is Record<string, unknown> => Boolean(item && typeof item === "object"))
    .map((item) => ({
      rule: String(item.rule ?? "policy"),
      status: String(item.status ?? "OK").toUpperCase(),
      code: String(item.code ?? ""),
      message: String(item.message ?? ""),
    }));
}

export function LeaveStatusBadge({ status }: { status: string | null | undefined }) {
  const norm = (status || "pending").toLowerCase();
  if (norm === "approved") {
    return (
      <Badge variant="success" className="text-[11px] bg-card">
        Approved
      </Badge>
    );
  }
  if (norm === "pending_hr_exception") {
    return (
      <Badge variant="warning" className="text-[11px] bg-card">
        Pending HR Exception
      </Badge>
    );
  }
  if (norm === "rejected") {
    return (
      <Badge
        variant="outline"
        className="text-[11px] bg-card text-destructive border-destructive/30"
      >
        Rejected
      </Badge>
    );
  }
  if (norm === "cancelled") {
    return (
      <Badge variant="outline" className="text-[11px] bg-card text-muted-foreground border-border">
        Cancelled
      </Badge>
    );
  }
  if (norm === "expired") {
    return (
      <Badge variant="outline" className="text-[11px] bg-card text-warning border-warning/30">
        Expired
      </Badge>
    );
  }
  return (
    <Badge variant="primary" className="text-[11px] bg-card">
      Pending
    </Badge>
  );
}

export function PolicyCheckBadge({ status }: { status: string | null | undefined }) {
  const norm = (status || "OK").toUpperCase();
  if (norm === "VIOLATION") {
    return (
      <Badge variant="warning" className="text-[10px] bg-card">
        Policy Violation
      </Badge>
    );
  }
  if (norm === "BLOCKED") {
    return (
      <Badge
        variant="outline"
        className="text-[10px] bg-card text-destructive border-destructive/30"
      >
        Blocked
      </Badge>
    );
  }
  return (
    <Badge variant="success" className="text-[10px] bg-card">
      Policy OK
    </Badge>
  );
}

export function CalendarSyncBadge({
  status,
}: {
  status: LeaveRequestResponse["calendar_sync"] | string | null | undefined;
}) {
  const norm = (status || "not_applicable").toLowerCase();

  if (norm === "synced") {
    return (
      <Badge variant="success" className="text-[10px] bg-card inline-flex items-center gap-1">
        <CalendarCheck2 className="h-3 w-3 shrink-0" aria-hidden="true" />
        <span>Calendar Synced</span>
      </Badge>
    );
  }
  if (norm === "pending") {
    return (
      <Badge variant="info" className="text-[10px] bg-card inline-flex items-center gap-1">
        <CalendarClock className="h-3 w-3 shrink-0" aria-hidden="true" />
        <span>Calendar Sync Pending</span>
      </Badge>
    );
  }
  if (norm === "failed") {
    return (
      <Badge variant="destructive" className="text-[10px] bg-card inline-flex items-center gap-1">
        <AlertTriangle className="h-3 w-3 shrink-0" aria-hidden="true" />
        <span>Calendar Sync Failed</span>
      </Badge>
    );
  }
  return (
    <Badge variant="outline" className="text-[10px] bg-card inline-flex items-center gap-1">
      <CalendarMinus className="h-3 w-3 shrink-0" aria-hidden="true" />
      <span>Calendar N/A</span>
    </Badge>
  );
}

export function RetryCalendarSyncDialogButton({
  request,
  isOffline,
}: {
  request: LeaveRequestResponse;
  isOffline: boolean;
}) {
  const access = useAccess();
  const retryMutation = useRetryLeaveCalendarSync();
  const pushToast = useToastStore((s) => s.pushToast);

  const [open, setOpen] = useState(false);
  const [dialogError, setDialogError] = useState<string | null>(null);

  if (!access.isHrAdmin || request.calendar_sync !== "failed") {
    return null;
  }

  const handleConfirm = async () => {
    if (retryMutation.isPending || isOffline) return;
    setDialogError(null);
    try {
      await retryMutation.mutateAsync(request.id);
      setOpen(false);
      pushToast({
        variant: "success",
        title: "Calendar Sync Retry Queued",
        description: `Queued Google Calendar retry for ${request.employee_name}'s ${request.leave_type_name} (${request.start_date} to ${request.end_date}).`,
      });
    } catch (err: unknown) {
      if (isAbortError(err)) return;
      const desc = describeApiError(err, "Failed to retry Google Calendar sync.");
      setDialogError(desc.action ? `${desc.title}: ${desc.message} ${desc.action}` : desc.message);
    }
  };

  return (
    <>
      <Button
        type="button"
        size="sm"
        variant="outline"
        disabled={retryMutation.isPending || isOffline}
        onClick={() => {
          setDialogError(null);
          setOpen(true);
        }}
        className="text-[11px] h-7 px-2.5 border-destructive/30 text-destructive hover:bg-destructive/10 inline-flex items-center gap-1"
      >
        <RefreshCw
          className={`h-3 w-3 ${retryMutation.isPending ? "animate-spin" : ""}`}
          aria-hidden="true"
        />
        Retry calendar sync
      </Button>

      <Dialog
        open={open}
        onOpenChange={(nextOpen) => {
          if (!retryMutation.isPending) {
            setOpen(nextOpen);
            if (!nextOpen) setDialogError(null);
          }
        }}
      >
        <DialogContent
          closeLabel="Cancel calendar sync retry"
          closeDisabled={retryMutation.isPending}
          onEscapeKeyDown={(e) => {
            if (retryMutation.isPending) e.preventDefault();
          }}
        >
          <DialogHeader>
            <DialogTitle>Retry Google Calendar Sync?</DialogTitle>
            <DialogDescription>
              This resets the failed calendar outbox job for{" "}
              <span className="font-semibold text-foreground">{request.employee_name}</span> (
              {request.start_date} to {request.end_date}) to pending so the background worker
              retries creating the all-day calendar event(s).
            </DialogDescription>
          </DialogHeader>

          {dialogError && (
            <div
              role="alert"
              className="rounded-small border border-destructive/30 bg-destructive/10 px-3 py-2 text-xs text-destructive"
            >
              {dialogError}
            </div>
          )}

          <DialogFooter>
            <Button
              type="button"
              variant="outline"
              disabled={retryMutation.isPending}
              onClick={() => {
                setOpen(false);
                setDialogError(null);
              }}
            >
              Cancel
            </Button>
            <Button
              type="button"
              disabled={retryMutation.isPending || isOffline}
              onClick={() => void handleConfirm()}
            >
              <RefreshCw
                className={`h-3.5 w-3.5 ${retryMutation.isPending ? "animate-spin" : ""}`}
                aria-hidden="true"
              />
              {retryMutation.isPending ? "Queuing Retry..." : "Confirm Retry"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  );
}
