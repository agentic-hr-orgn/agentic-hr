"use client";

import React, { useRef, useState } from "react";
import Link from "next/link";
import {
  AlertTriangle,
  ArrowLeft,
  ArrowRight,
  CheckCircle2,
  RefreshCw,
  Rocket,
  Users2,
  XCircle,
} from "lucide-react";
import type { OnboardingLaunchResponse, OnboardingState } from "@agentic-hr/contracts";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { useAccess } from "@/hooks/use-access";
import { useFormatters } from "@/hooks/use-formatters";
import { useLaunchWorkspace, useOnboardingReadiness } from "@/hooks/use-onboarding";
import { isOfflineError } from "@/lib/api-request";

interface Step5TestLaunchProps {
  onboardingState?: OnboardingState;
  onBack: () => void;
  onNavigateToStep: (step: number) => void;
}

export function Step5TestLaunch({
  onboardingState,
  onBack,
  onNavigateToStep,
}: Step5TestLaunchProps) {
  const access = useAccess();
  const { formatDateTime } = useFormatters();
  const {
    data: readiness,
    isLoading,
    error: readinessError,
    refetch,
    isFetching,
  } = useOnboardingReadiness();
  const launchWorkspace = useLaunchWorkspace();

  // Stable per-attempt idempotency key so retries safely replay the same launch intent
  const launchKeyRef = useRef<string | null>(null);

  const [launchResult, setLaunchResult] = useState<OnboardingLaunchResponse | null>(null);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);

  const isAlreadyLive = Boolean(launchResult?.is_live || onboardingState?.is_live);
  const launchedAtDisplay = launchResult?.launched_at || onboardingState?.launched_at || null;
  const canLaunchRole = access.isHrAdmin;
  const canGoLive = Boolean(readiness?.can_go_live);

  const liveReadinessError =
    readinessError && !isOfflineError(readinessError) ? readinessError.message : null;

  const checklistItems = [
    {
      key: "connectors",
      label: "Google Workspace Connectors OK",
      ok: readiness?.connectors_ok ?? false,
      count: readiness?.counts.connectors ?? 0,
      targetStep: 1,
      detail: readiness?.connectors_ok
        ? "Connected and verified under ADR-006 scopes."
        : "Connect Google Workspace in Step 1 before launch.",
    },
    {
      key: "policies",
      label: "At least 1 Policy Uploaded",
      ok: readiness?.policies_ok ?? false,
      count: readiness?.counts.policies ?? 0,
      targetStep: 2,
      detail: readiness?.policies_ok
        ? `${readiness?.counts.policies ?? 0} policy document(s) staged.`
        : "Upload at least 1 HR policy document in Step 2.",
    },
    {
      key: "departments",
      label: "At least 1 Department Configured",
      ok: readiness?.departments_ok ?? false,
      count: readiness?.counts.departments ?? 0,
      targetStep: 3,
      detail: readiness?.departments_ok
        ? `${readiness?.counts.departments ?? 0} department(s) active.`
        : "Create at least 1 department in Step 3.",
    },
    {
      key: "employees",
      label: "At least 1 Employee Added",
      ok: readiness?.employees_ok ?? false,
      count: readiness?.counts.employees ?? 0,
      targetStep: 4,
      detail: readiness?.employees_ok
        ? `${readiness?.counts.employees ?? 0} employee record(s) committed.`
        : "Import or add at least 1 employee in Step 4.",
    },
  ];

  const handleGoLive = async () => {
    if (!canGoLive || !canLaunchRole || isAlreadyLive) return;
    if (!launchKeyRef.current) {
      const randomPart =
        typeof crypto !== "undefined" && typeof crypto.randomUUID === "function"
          ? crypto.randomUUID()
          : `${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
      launchKeyRef.current = `onboarding-launch-${randomPart}`;
    }
    setErrorMessage(null);
    try {
      const res = await launchWorkspace.mutateAsync({
        idempotencyKey: launchKeyRef.current,
      });
      setLaunchResult(res);
    } catch (err: unknown) {
      setErrorMessage(err instanceof Error ? err.message : "Workspace launch failed.");
    }
  };

  return (
    <div className="space-y-6">
      {(errorMessage || liveReadinessError) && (
        <div
          role="alert"
          className="flex items-center justify-between rounded-medium border border-destructive/30 bg-destructive/10 px-4 py-3 text-xs text-destructive"
        >
          <div className="flex items-center gap-2">
            <XCircle className="h-4 w-4 text-destructive shrink-0" aria-hidden="true" />
            <span className="font-medium">{errorMessage || liveReadinessError}</span>
          </div>
          {errorMessage && (
            <button
              type="button"
              onClick={() => setErrorMessage(null)}
              className="font-bold text-destructive hover:text-destructive px-1"
              aria-label="Dismiss error"
            >
              &times;
            </button>
          )}
        </div>
      )}

      {/* Workspace Already Live or Just Launched Banner */}
      {isAlreadyLive && (
        <div
          role="status"
          aria-live="polite"
          className="rounded-medium border border-success/30 bg-success/10 p-5 shadow-sm"
        >
          <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4">
            <div className="space-y-1">
              <div className="flex items-center gap-2">
                <CheckCircle2 className="h-5 w-5 text-success shrink-0" aria-hidden="true" />
                <h3 className="text-base font-bold text-foreground">Workspace is Live</h3>
                <Badge variant="success" className="bg-card">
                  Launched
                </Badge>
              </div>
              <p className="text-xs text-success">
                Launched at{" "}
                <span className="font-semibold">{formatDateTime(launchedAtDisplay)}</span>.
                {launchResult && (
                  <>
                    {" "}
                    Invitations dispatched: <strong>
                      {launchResult.invitations_sent}
                    </strong> sent, <strong>{launchResult.invitations_skipped}</strong> skipped •{" "}
                    <strong>{launchResult.sheets_queued}</strong> Sheets sync row(s) queued.
                  </>
                )}
              </p>
            </div>
            <Link
              href="/employees"
              className="inline-flex items-center gap-2 rounded-small bg-sidebar px-4 py-2 text-xs font-semibold text-sidebar-foreground hover:bg-primary hover:text-primary-foreground transition-colors shrink-0"
            >
              <Users2 className="h-4 w-4" aria-hidden="true" />
              Open Employee Directory
              <ArrowRight className="h-3.5 w-3.5" aria-hidden="true" />
            </Link>
          </div>
        </div>
      )}

      <Card className="border border-border bg-card shadow-sm">
        <CardHeader>
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div>
              <CardTitle className="text-base text-foreground">
                Step 5 — Readiness Checklist &amp; Workspace Launch
              </CardTitle>
              <CardDescription className="text-xs text-muted-foreground">
                All four deterministic readiness gates must be green before launching your tenant
                workspace and sending onboarding invitations.
              </CardDescription>
            </div>
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={() => void refetch()}
              disabled={isFetching}
              className="inline-flex items-center gap-1.5"
            >
              <RefreshCw
                className={`h-3.5 w-3.5 ${isFetching ? "animate-spin" : ""}`}
                aria-hidden="true"
              />
              Refresh Checklist
            </Button>
          </div>
        </CardHeader>

        <CardContent className="space-y-6">
          {isLoading ? (
            <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 animate-pulse" aria-busy="true">
              {Array.from({ length: 4 }).map((_, idx) => (
                <div key={idx} className="h-24 rounded-small bg-muted" />
              ))}
            </div>
          ) : (
            <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
              {checklistItems.map((item) => (
                <div
                  key={item.key}
                  className={`flex flex-col justify-between gap-3 rounded-small border p-4 ${
                    item.ok ? "border-success/30 bg-success/10" : "border-warning/30 bg-warning/10"
                  }`}
                >
                  <div className="flex items-start justify-between gap-2">
                    <div className="flex items-start gap-2.5">
                      {item.ok ? (
                        <CheckCircle2
                          className="mt-0.5 h-5 w-5 text-success shrink-0"
                          aria-hidden="true"
                        />
                      ) : (
                        <AlertTriangle
                          className="mt-0.5 h-5 w-5 text-warning shrink-0"
                          aria-hidden="true"
                        />
                      )}
                      <div>
                        <p className="text-xs font-bold text-foreground">{item.label}</p>
                        <p className="mt-0.5 text-[11px] text-muted-foreground">{item.detail}</p>
                      </div>
                    </div>
                    <Badge variant={item.ok ? "success" : "warning"} className="bg-card">
                      {item.ok ? "Ready" : "Pending"}
                    </Badge>
                  </div>

                  {!item.ok && (
                    <div>
                      <button
                        type="button"
                        onClick={() => onNavigateToStep(item.targetStep)}
                        className="text-[11px] font-semibold text-primary hover:underline"
                      >
                        Fix in Step {item.targetStep} &rarr;
                      </button>
                    </div>
                  )}
                </div>
              ))}
            </div>
          )}

          {/* Informational Non-Blocking Google Sheets Provisioning Status (P3-52) */}
          {!isLoading && readiness && (
            <div
              role="status"
              data-testid="sheets-registered-info"
              className="flex flex-wrap items-center justify-between gap-2 rounded-small border border-border bg-muted/40 px-4 py-2.5 text-xs"
            >
              <div className="flex items-center gap-2 text-muted-foreground">
                <CheckCircle2
                  className={`h-4 w-4 shrink-0 ${
                    readiness.sheets_registered ? "text-success" : "text-muted-foreground"
                  }`}
                  aria-hidden="true"
                />
                <span>
                  {readiness.sheets_registered
                    ? "Google Sheets sync tabs are provisioned for this tenant."
                    : "Optional: Google Sheets sync tabs are not yet provisioned. You can launch now and provision them later in Settings \u2192 Connectors."}
                </span>
              </div>
              <Badge
                variant={readiness.sheets_registered ? "success" : "outline"}
                className="bg-card"
              >
                {readiness.sheets_registered ? "Sheets Provisioned" : "Optional"}
              </Badge>
            </div>
          )}

          {/* Go-Live CTA Bar */}
          <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4 rounded-medium border border-border bg-background p-4">
            <div className="text-xs text-muted-foreground">
              {isAlreadyLive ? (
                <span className="font-semibold text-success">
                  Workspace launch has already been completed for this tenant.
                </span>
              ) : canGoLive ? (
                <span className="font-semibold text-success">
                  All readiness checks passed. Ready to launch workspace and invite employees.
                </span>
              ) : (
                <span className="font-medium text-warning">
                  Complete all 4 checklist items above to enable Go Live.
                </span>
              )}
              {!canLaunchRole && (
                <span className="mt-1 block text-[11px] text-destructive">
                  Only Owner or HR Head roles can execute Go Live.
                </span>
              )}
            </div>

            <Button
              type="button"
              onClick={() => void handleGoLive()}
              disabled={!canGoLive || !canLaunchRole || isAlreadyLive || launchWorkspace.isPending}
              className="bg-primary text-primary-foreground hover:bg-primary-hover disabled:cursor-not-allowed disabled:opacity-50 inline-flex items-center gap-2 shrink-0"
            >
              <Rocket className="h-4 w-4" aria-hidden="true" />
              {launchWorkspace.isPending
                ? "Launching Workspace..."
                : isAlreadyLive
                  ? "Workspace Live"
                  : "Go Live & Send Invitations"}
            </Button>
          </div>
        </CardContent>
      </Card>

      <div className="flex items-center justify-between pt-2">
        <Button type="button" variant="outline" onClick={onBack}>
          <ArrowLeft className="mr-1.5 h-4 w-4" aria-hidden="true" />
          Back
        </Button>
      </div>
    </div>
  );
}
