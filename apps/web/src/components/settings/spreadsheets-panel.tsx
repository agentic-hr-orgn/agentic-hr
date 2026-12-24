"use client";

import React, { useId, useState } from "react";
import { AlertTriangle, CheckCircle2, ExternalLink, FileSpreadsheet, Lock } from "lucide-react";
import type { ConnectorResponse } from "@agentic-hr/contracts";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { StatePanel } from "@/components/ui/state-panel";
import { useAccess } from "@/hooks/use-access";
import { useFormatters } from "@/hooks/use-formatters";
import { useHydrated } from "@/hooks/use-hydrated";
import {
  useProvisionSpreadsheets,
  useTenantSpreadsheets,
  type TenantSpreadsheetResponse,
} from "@/hooks/use-sheets-registry";
import { describeApiError } from "@/lib/api-errors";
import { ApiHttpError, isAbortError, isOfflineError } from "@/lib/api-request";

interface SpreadsheetsPanelProps {
  activeConnector: ConnectorResponse | null;
  isOffline: boolean;
  useFakeIntegrations: boolean;
}

const PURPOSE_LABELS: Record<string, string> = {
  employee_directory: "Employee Directory",
  leave_tracker: "Leave Tracker",
  attendance: "Attendance",
};

function isExternalSheetId(spreadsheetId: string | null | undefined): boolean {
  if (!spreadsheetId) return false;
  const trimmed = spreadsheetId.trim();
  if (!trimmed) return false;
  return !trimmed.startsWith("fake_") && !trimmed.startsWith("default_");
}

function getProvisionDisabledReason(
  isOffline: boolean,
  activeConnector: ConnectorResponse | null
): string | null {
  if (isOffline) {
    return "Offline: cannot provision Google Spreadsheets while the backend is unreachable.";
  }
  if (!activeConnector) {
    return "Connect a Google Workspace account above before provisioning spreadsheets.";
  }
  if (activeConnector.status === "needs_reconnect" || activeConnector.status === "expired") {
    return "Google Workspace authorization expired. Reconnect OAuth before provisioning.";
  }
  if (activeConnector.status === "revoked") {
    return "Google Workspace connector is revoked. Reconnect OAuth before provisioning.";
  }
  if (activeConnector.jobs_paused) {
    return "Google Workspace background jobs are paused. Refresh or reconnect the connector first.";
  }
  if (activeConnector.is_read_only) {
    return "Read-Only Mode is active. Disable Read-Only Mode before provisioning spreadsheets.";
  }
  return null;
}

export function SpreadsheetsPanel({
  activeConnector,
  isOffline,
  useFakeIntegrations,
}: SpreadsheetsPanelProps) {
  const captionId = useId();
  const hydrated = useHydrated();
  const access = useAccess();
  const { formatDateTime } = useFormatters();

  const {
    data: spreadsheets = [],
    isLoading,
    isFetching,
    error,
    refetch,
  } = useTenantSpreadsheets(!isOffline);
  const provisionMutation = useProvisionSpreadsheets();

  const [actionError, setActionError] = useState<string | null>(null);
  const [actionSuccess, setActionSuccess] = useState<string | null>(null);

  const canProvision = hydrated && access.isHrAdmin;
  const canViewRegistry = hydrated && access.canManageConnectors;
  const effectiveOffline = isOffline || isOfflineError(error);
  const liveHttpError = error && !isOfflineError(error) ? error : null;
  const disabledReason = getProvisionDisabledReason(effectiveOffline, activeConnector);

  const handleProvision = async () => {
    if (!canProvision || disabledReason || provisionMutation.isPending) return;
    setActionError(null);
    setActionSuccess(null);

    try {
      const res = await provisionMutation.mutateAsync({});
      const count = res.spreadsheets?.length ?? 0;
      setActionSuccess(
        count > 0
          ? `Provisioned ${count} synced view tab(s) in "${res.title}".`
          : `Provisioned workspace spreadsheet "${res.title}".`
      );
    } catch (err: unknown) {
      if (isAbortError(err)) return;
      const desc = describeApiError(err, "Failed to provision Google Spreadsheets.");
      setActionError(desc.action ? `${desc.title}: ${desc.message} ${desc.action}` : desc.message);
    }
  };

  const renderBody = () => {
    if (!hydrated || isLoading) {
      return (
        <StatePanel
          variant="loading"
          title="Loading spreadsheet registry..."
          description="Checking registered Google Sheets synced views from PostgreSQL."
        />
      );
    }

    if (!canViewRegistry) {
      return (
        <div className="flex items-center gap-2 rounded-medium border border-border bg-background px-4 py-3 text-xs text-muted-foreground">
          <Lock className="h-4 w-4 shrink-0" aria-hidden="true" />
          <span>
            Workspace spreadsheet registry requires a verified Owner, Manager, or HR Head role.
          </span>
        </div>
      );
    }

    if (effectiveOffline && spreadsheets.length === 0) {
      return (
        <StatePanel
          variant="offline"
          title="Spreadsheet registry unavailable"
          actionLabel="Retry"
          onAction={() => void refetch()}
          actionLoading={isFetching}
        />
      );
    }

    if (liveHttpError && spreadsheets.length === 0) {
      const desc = describeApiError(liveHttpError, "Unable to load registered spreadsheets.");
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

    if (spreadsheets.length === 0) {
      return (
        <div
          role="status"
          aria-live="polite"
          className="rounded-medium border border-dashed border-border bg-background px-5 py-6 text-center space-y-2"
        >
          <p className="text-xs font-semibold text-foreground">
            No spreadsheet registered (<code className="font-mono">NO_SPREADSHEET_REGISTERED</code>)
          </p>
          <p className="text-[11px] text-muted-foreground max-w-lg mx-auto">
            PostgreSQL remains authoritative. Changes queue safely until an Owner or HR Head
            provisions the synced Google Spreadsheet with Employees, Leave Tracker, and Attendance
            tabs.
          </p>
        </div>
      );
    }

    return (
      <div
        tabIndex={0}
        role="region"
        aria-labelledby={captionId}
        className="overflow-auto rounded-medium border border-border"
      >
        <table className="w-full min-w-[700px] border-separate border-spacing-0 text-left text-xs">
          <caption id={captionId} className="sr-only">
            Registered Google Sheets synced views
          </caption>
          <thead className="bg-background text-[11px] uppercase tracking-wide text-muted-foreground">
            <tr>
              <th scope="col" className="border-b border-border px-3.5 py-2.5 font-semibold">
                Purpose
              </th>
              <th scope="col" className="border-b border-border px-3 py-2.5 font-semibold">
                Sheet Tab
              </th>
              <th scope="col" className="border-b border-border px-3 py-2.5 font-semibold">
                Spreadsheet Title
              </th>
              <th scope="col" className="border-b border-border px-3 py-2.5 font-semibold">
                Status
              </th>
              <th scope="col" className="border-b border-border px-3 py-2.5 font-semibold">
                Last Synced
              </th>
              <th scope="col" className="border-b border-border px-3.5 py-2.5 font-semibold">
                Last Reconciled
              </th>
            </tr>
          </thead>
          <tbody className="divide-y divide-border bg-card">
            {spreadsheets.map((row: TenantSpreadsheetResponse) => {
              const showExternalLink =
                !useFakeIntegrations && isExternalSheetId(row.spreadsheet_id);
              const purposeLabel = PURPOSE_LABELS[row.purpose] ?? row.purpose;
              const isActive = row.status.toLowerCase() === "active";

              return (
                <tr key={row.id} className="hover:bg-muted/60">
                  <th scope="row" className="px-3.5 py-2.5 font-semibold text-foreground text-left">
                    {purposeLabel}
                  </th>
                  <td className="px-3 py-2.5 font-mono text-[11px] text-foreground">
                    {row.sheet_name}
                  </td>
                  <td className="px-3 py-2.5">
                    {showExternalLink ? (
                      <a
                        href={`https://docs.google.com/spreadsheets/d/${encodeURIComponent(row.spreadsheet_id)}`}
                        target="_blank"
                        rel="noopener noreferrer"
                        className="inline-flex items-center gap-1 font-medium text-primary hover:underline"
                      >
                        <span>{row.title}</span>
                        <ExternalLink className="h-3 w-3 shrink-0" aria-hidden="true" />
                      </a>
                    ) : (
                      <span className="font-medium text-foreground">{row.title}</span>
                    )}
                  </td>
                  <td className="px-3 py-2.5">
                    <Badge variant={isActive ? "success" : "outline"} className="text-[10px]">
                      {row.status}
                    </Badge>
                  </td>
                  <td className="px-3 py-2.5 text-[11px] text-muted-foreground whitespace-nowrap">
                    {row.last_synced_at ? formatDateTime(row.last_synced_at) : "Never"}
                  </td>
                  <td className="px-3.5 py-2.5 text-[11px] text-muted-foreground whitespace-nowrap">
                    {row.last_reconciled_at ? formatDateTime(row.last_reconciled_at) : "Never"}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    );
  };

  return (
    <Card className="md:col-span-2 border border-border shadow-sm bg-card">
      <CardHeader>
        <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3">
          <div className="flex items-start gap-2.5">
            <div className="h-9 w-9 shrink-0 rounded-medium bg-primary/10 flex items-center justify-center text-primary">
              <FileSpreadsheet className="h-5 w-5" aria-hidden="true" />
            </div>
            <div>
              <CardTitle className="text-base text-foreground">
                Google Sheets Synced Views (ADR 005 &amp; ADR 012)
              </CardTitle>
              <CardDescription className="text-xs text-muted-foreground">
                Registered one-way synced view tabs backed by PostgreSQL authoritative tables.
              </CardDescription>
            </div>
          </div>

          {canProvision && (
            <Button
              type="button"
              size="sm"
              disabled={Boolean(disabledReason) || provisionMutation.isPending}
              onClick={() => void handleProvision()}
              className="shrink-0"
            >
              <FileSpreadsheet className="h-3.5 w-3.5" aria-hidden="true" />
              {provisionMutation.isPending ? "Provisioning..." : "Provision spreadsheets"}
            </Button>
          )}
        </div>

        {canProvision && disabledReason && (
          <p className="mt-2 flex items-center gap-1.5 text-[11px] text-warning">
            <AlertTriangle className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
            <span>{disabledReason}</span>
          </p>
        )}
      </CardHeader>

      <CardContent className="space-y-3">
        {actionError && (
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

        {renderBody()}
      </CardContent>
    </Card>
  );
}
