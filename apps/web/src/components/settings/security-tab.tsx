"use client";

import React, { useState } from "react";
import {
  AlertTriangle,
  CheckCircle2,
  Lock,
  ShieldCheck,
  ToggleLeft,
  ToggleRight,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { StatePanel } from "@/components/ui/state-panel";
import { useAccess } from "@/hooks/use-access";
import { useFormatters } from "@/hooks/use-formatters";
import { useHydrated } from "@/hooks/use-hydrated";
import {
  useTenantSecuritySettings,
  useUpdateTenantSecuritySettings,
} from "@/hooks/use-tenant-security";
import { describeApiError } from "@/lib/api-errors";
import { ApiHttpError, isAbortError, isOfflineError } from "@/lib/api-request";

interface SecurityTabProps {
  isOffline?: boolean;
}

export function SecurityTab({ isOffline = false }: SecurityTabProps) {
  const hydrated = useHydrated();
  const access = useAccess();
  const { formatDateTime } = useFormatters();

  const {
    data: settings,
    isLoading,
    isFetching,
    error,
    refetch,
  } = useTenantSecuritySettings(!isOffline);
  const updateMutation = useUpdateTenantSecuritySettings();

  const [disableDialogOpen, setDisableDialogOpen] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);
  const [actionSuccess, setActionSuccess] = useState<string | null>(null);

  if (!hydrated) {
    return (
      <StatePanel
        variant="loading"
        title="Loading security settings..."
        description="Checking authoritative governance state from FastAPI."
      />
    );
  }

  if (!access.isHrAdmin) {
    return (
      <StatePanel
        variant="http_error"
        title="Restricted Governance Settings"
        description="Security settings are visible only to Organization Owners and HR Heads."
        statusCode={403}
        errorCode="FORBIDDEN"
      />
    );
  }

  const effectiveOffline = isOffline || isOfflineError(error);
  const liveHttpError = error && !isOfflineError(error) ? error : null;
  const isOwner = access.isOwner;
  const isReadOnlyHrHead = access.isHrHead && !isOwner;

  const commitMakerCheckerChange = async (nextValue: boolean) => {
    if (!isOwner || updateMutation.isPending || effectiveOffline) return;
    setActionError(null);
    setActionSuccess(null);

    try {
      const updated = await updateMutation.mutateAsync({
        maker_checker_enforced: nextValue,
      });
      setDisableDialogOpen(false);
      setActionSuccess(
        updated.maker_checker_enforced
          ? "Maker-Checker enforcement is now active. Requesters cannot approve their own submissions."
          : "Maker-Checker enforcement has been disabled. Organization Owners may now self-approve eligible requests."
      );
    } catch (err: unknown) {
      if (isAbortError(err)) return;
      const desc = describeApiError(err, "Failed to update security settings.");
      setActionError(desc.action ? `${desc.title}: ${desc.message} ${desc.action}` : desc.message);
    }
  };

  const handleToggleClick = () => {
    if (!isOwner || !settings || updateMutation.isPending || effectiveOffline) return;
    setActionError(null);
    setActionSuccess(null);
    if (settings.maker_checker_enforced) {
      setDisableDialogOpen(true);
    } else {
      void commitMakerCheckerChange(true);
    }
  };

  if (isLoading) {
    return (
      <StatePanel
        variant="loading"
        title="Loading security settings..."
        description="Fetching Maker-Checker governance configuration from PostgreSQL."
      />
    );
  }

  if (effectiveOffline && !settings) {
    return (
      <StatePanel
        variant="offline"
        actionLabel="Retry"
        onAction={() => void refetch()}
        actionLoading={isFetching}
      />
    );
  }

  if (liveHttpError && !settings) {
    const desc = describeApiError(liveHttpError, "Unable to load security settings.");
    return (
      <StatePanel
        variant="http_error"
        title={desc.title}
        description={desc.action ? `${desc.message} ${desc.action}` : desc.message}
        statusCode={liveHttpError instanceof ApiHttpError ? liveHttpError.status : undefined}
        errorCode={desc.code ?? undefined}
        actionLabel="Retry"
        onAction={() => void refetch()}
        actionLoading={isFetching}
      />
    );
  }

  const enforced = settings?.maker_checker_enforced ?? true;

  return (
    <div className="space-y-4">
      {actionError && !disableDialogOpen && (
        <div
          role="alert"
          className="flex items-start gap-2 rounded-medium border border-destructive/30 bg-destructive/10 px-4 py-3 text-xs text-destructive"
        >
          <AlertTriangle className="h-4 w-4 shrink-0 mt-0.5" aria-hidden="true" />
          <span className="font-medium">{actionError}</span>
        </div>
      )}

      {actionSuccess && (
        <div
          role="status"
          aria-live="polite"
          className="flex items-start gap-2 rounded-medium border border-success/30 bg-success/10 px-4 py-3 text-xs text-success"
        >
          <CheckCircle2 className="h-4 w-4 shrink-0 mt-0.5" aria-hidden="true" />
          <span className="font-medium">{actionSuccess}</span>
        </div>
      )}

      <Card className="border border-border bg-card shadow-sm">
        <CardHeader>
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2.5">
              <div className="flex h-9 w-9 items-center justify-center rounded-medium bg-primary/10 text-primary">
                <ShieldCheck className="h-5 w-5" aria-hidden="true" />
              </div>
              <div>
                <CardTitle className="text-base text-foreground">
                  Approval Governance &amp; Maker-Checker
                </CardTitle>
                <CardDescription className="text-xs text-muted-foreground">
                  Control whether requesters—including Organization Owners—can approve their own
                  Stage 2 governance requests.
                </CardDescription>
              </div>
            </div>
            <Badge variant={enforced ? "success" : "warning"}>
              {enforced ? "Enforced" : "Single-Approver Mode"}
            </Badge>
          </div>
        </CardHeader>

        <CardContent className="space-y-4 text-xs">
          <div className="rounded-medium border border-border bg-background p-4 space-y-3">
            <div className="flex flex-wrap items-center justify-between gap-4">
              <div className="space-y-1 max-w-xl">
                <span className="font-semibold text-foreground block">
                  Maker-Checker Enforcement
                </span>
                <p className="text-[11px] text-muted-foreground leading-relaxed">
                  When enabled (recommended default), self-approval attempts return{" "}
                  <code className="font-mono text-foreground">MAKER_CHECKER_VIOLATION</code> (HTTP
                  403) so a second authorized reviewer must approve sensitive changes.
                </p>
              </div>

              <button
                type="button"
                role="switch"
                aria-checked={enforced}
                aria-label="Toggle Maker-Checker Enforcement"
                disabled={!isOwner || !settings || updateMutation.isPending || effectiveOffline}
                onClick={handleToggleClick}
                className={`inline-flex items-center gap-2 rounded-small px-2 py-1 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring transition-opacity ${
                  !isOwner || !settings || updateMutation.isPending || effectiveOffline
                    ? "cursor-not-allowed opacity-60"
                    : "cursor-pointer"
                }`}
              >
                <span className="text-[11px] font-semibold text-foreground">
                  {updateMutation.isPending ? "Saving..." : enforced ? "On" : "Off"}
                </span>
                {enforced ? (
                  <ToggleRight className="h-7 w-7 text-primary" aria-hidden="true" />
                ) : (
                  <ToggleLeft className="h-7 w-7 text-muted-foreground" aria-hidden="true" />
                )}
              </button>
            </div>

            {isReadOnlyHrHead && (
              <p className="flex items-center gap-1.5 border-t border-border pt-2.5 text-[11px] text-muted-foreground">
                <Lock className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                <span>
                  Read-only view: Only an Organization Owner can modify Maker-Checker enforcement.
                </span>
              </p>
            )}

            {effectiveOffline && settings && (
              <p className="flex items-center gap-1.5 border-t border-border pt-2.5 text-[11px] text-warning">
                <AlertTriangle className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                <span>Cannot update security settings while offline.</span>
              </p>
            )}

            <div className="grid grid-cols-1 gap-2 border-t border-border pt-2.5 sm:grid-cols-2 text-[11px]">
              <div>
                <span className="text-muted-foreground block">Last Updated</span>
                <span className="font-medium text-foreground">
                  {settings?.updated_at ? formatDateTime(settings.updated_at) : "Default policy"}
                </span>
              </div>
              <div>
                <span className="text-muted-foreground block">Governance Audit</span>
                <span className="font-medium text-foreground">
                  Every change writes an immutable audit log entry.
                </span>
              </div>
            </div>
          </div>

          <div className="rounded-medium border border-border bg-muted/40 p-3.5 text-[11px] text-muted-foreground space-y-1">
            <p className="font-semibold text-foreground">
              Why self-approval returns MAKER_CHECKER_VIOLATION
            </p>
            <p>
              Stage 2 approvals enforce separation of duties across leave exceptions, policy
              publishes, payroll adjustments, and post-lock attendance edits. Disabling this control
              removes dual-review protection for Organization Owners only; non-Owners can never
              self-approve their own requests.
            </p>
          </div>
        </CardContent>
      </Card>

      <Dialog
        open={disableDialogOpen}
        onOpenChange={(nextOpen) => {
          if (!updateMutation.isPending) {
            setDisableDialogOpen(nextOpen);
            if (!nextOpen) {
              setActionError(null);
            }
          }
        }}
      >
        <DialogContent
          closeLabel="Cancel disabling Maker-Checker"
          closeDisabled={updateMutation.isPending}
          onEscapeKeyDown={(e) => {
            if (updateMutation.isPending) e.preventDefault();
          }}
        >
          <DialogHeader>
            <div className="flex items-center gap-2 text-warning">
              <AlertTriangle className="h-5 w-5 shrink-0" aria-hidden="true" />
              <DialogTitle>Disable Maker-Checker Enforcement?</DialogTitle>
            </div>
            <DialogDescription>
              Disabling Maker-Checker allows Organization Owners to self-approve their own sensitive
              Stage 2 requests (including policy publishes, leave exceptions, and post-lock
              attendance edits). This weakens dual-control governance and is permanently recorded in
              the audit log.
            </DialogDescription>
          </DialogHeader>

          {actionError && (
            <div
              role="alert"
              className="rounded-small border border-destructive/30 bg-destructive/10 px-3 py-2 text-xs text-destructive"
            >
              {actionError}
            </div>
          )}

          <DialogFooter>
            <Button
              type="button"
              variant="outline"
              disabled={updateMutation.isPending}
              onClick={() => {
                setDisableDialogOpen(false);
                setActionError(null);
              }}
            >
              Keep Enforced
            </Button>
            <Button
              type="button"
              variant="destructive"
              disabled={updateMutation.isPending || effectiveOffline}
              onClick={() => void commitMakerCheckerChange(false)}
            >
              {updateMutation.isPending ? "Disabling..." : "Disable Maker-Checker"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}
