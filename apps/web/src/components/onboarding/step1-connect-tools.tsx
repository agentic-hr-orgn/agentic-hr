"use client";

import React, { useState } from "react";
import {
  ArrowRight,
  CheckCircle2,
  Lock,
  Mail,
  RefreshCw,
  ToggleLeft,
  ToggleRight,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { StatePanel } from "@/components/ui/state-panel";
import { useAccess } from "@/hooks/use-access";
import {
  selectPrimaryConnector,
  useConnectors,
  useGoogleAuthorize,
  useReconnectConnector,
  useRefreshConnector,
  useToggleReadOnly,
} from "@/hooks/use-connectors";
import { ApiHttpError, isOfflineError } from "@/lib/api-request";

interface Step1ConnectToolsProps {
  isSavingStep: boolean;
  onSaveAndContinue: () => void;
}

export function Step1ConnectTools({ isSavingStep, onSaveAndContinue }: Step1ConnectToolsProps) {
  const access = useAccess();
  const { data: connectors, isLoading, error: connectorsError, refetch } = useConnectors();
  const toggleReadOnly = useToggleReadOnly();
  const refreshConnector = useRefreshConnector();
  const reconnectConnector = useReconnectConnector();
  const googleAuthorize = useGoogleAuthorize();

  const [actionError, setActionError] = useState<string | null>(null);
  const [actionSuccess, setActionSuccess] = useState<string | null>(null);

  const canManage = access.canManageConnectors;
  const connector = selectPrimaryConnector(connectors);
  const isOffline = Boolean(connectorsError && isOfflineError(connectorsError));
  const httpError = connectorsError && !isOfflineError(connectorsError) ? connectorsError : null;

  const handleStartOAuth = () => {
    if (!canManage) return;
    setActionError(null);
    googleAuthorize.mutate(undefined, {
      onSuccess: (res) => {
        if (res.authorization_url && typeof window !== "undefined") {
          window.location.assign(res.authorization_url);
        }
      },
      onError: (err) => {
        setActionError(err.message || "Failed to start Google Workspace authorization.");
      },
    });
  };

  const handleToggleReadOnly = () => {
    if (!canManage || !connector) return;
    setActionError(null);
    setActionSuccess(null);
    toggleReadOnly.mutate(
      { credentialId: connector.id, isReadOnly: !connector.is_read_only },
      {
        onSuccess: (updated) => {
          setActionSuccess(
            updated.is_read_only
              ? "Read-Only Mode enabled. Outbound writes are safely blocked."
              : "Read-Only Mode disabled. Outbound Gmail, Drive, and Calendar writes are active."
          );
        },
        onError: (err) => {
          setActionError(err.message || "Failed to update Read-Only Mode.");
        },
      }
    );
  };

  const handleRefreshToken = () => {
    if (!canManage || !connector) return;
    setActionError(null);
    setActionSuccess(null);
    refreshConnector.mutate(connector.id, {
      onSuccess: () => {
        setActionSuccess("OAuth access token refreshed (+1h expiry).");
      },
      onError: (err) => {
        setActionError(err.message || "Failed to refresh OAuth token.");
      },
    });
  };

  const handleReconnect = () => {
    if (!canManage || !connector) return;
    setActionError(null);
    setActionSuccess(null);
    reconnectConnector.mutate(connector.id, {
      onSuccess: () => {
        setActionSuccess("Google Workspace connector reconnected.");
      },
      onError: (err) => {
        setActionError(err.message || "Failed to reconnect Google Workspace.");
      },
    });
  };

  const renderContent = () => {
    if (isLoading) {
      return (
        <StatePanel
          variant="loading"
          title="Loading connector status..."
          description="Fetching Google Workspace connection state from PostgreSQL."
        />
      );
    }

    if (isOffline) {
      return <StatePanel variant="offline" actionLabel="Retry" onAction={() => refetch()} />;
    }

    if (httpError) {
      return (
        <StatePanel
          variant="http_error"
          title="Failed to load connector"
          description={httpError.message}
          statusCode={httpError instanceof ApiHttpError ? httpError.status : undefined}
          errorCode={httpError instanceof ApiHttpError ? httpError.code : undefined}
          actionLabel="Retry"
          onAction={() => refetch()}
        />
      );
    }

    if (!connector) {
      return (
        <StatePanel
          variant="not_connected"
          description="Connect Google Workspace to verify least-privilege scopes before launching your workspace."
          actionLabel={canManage ? "Connect Google Workspace" : undefined}
          onAction={canManage ? handleStartOAuth : undefined}
          actionLoading={googleAuthorize.isPending}
        />
      );
    }

    const isReadOnly = connector.is_read_only;
    const isNeedsReconnect =
      connector.status === "needs_reconnect" || connector.status === "expired";
    const isRevoked = connector.status === "revoked";
    const isPaused = Boolean(connector.jobs_paused) && !isNeedsReconnect && !isRevoked;

    return (
      <>
        {isNeedsReconnect && (
          <StatePanel
            variant="needs_reconnect"
            description="Automated emails and sync jobs are paused until Google Workspace is reconnected."
            actionLabel={canManage ? "Reconnect OAuth" : undefined}
            onAction={canManage ? handleReconnect : undefined}
            actionLoading={reconnectConnector.isPending}
          />
        )}
        {isRevoked && (
          <StatePanel
            variant="revoked"
            actionLabel={canManage ? "Reconnect OAuth" : undefined}
            onAction={canManage ? handleReconnect : undefined}
            actionLoading={reconnectConnector.isPending}
          />
        )}
        {isPaused && (
          <StatePanel
            variant="paused"
            actionLabel={canManage ? "Refresh Token" : undefined}
            onAction={canManage ? handleRefreshToken : undefined}
            actionLoading={refreshConnector.isPending}
          />
        )}

        <div className="border-b border-border pb-3">
          <span className="block text-[11px] text-muted-foreground">Connected Account Email</span>
          <span className="font-mono font-semibold text-foreground">{connector.account_email}</span>
        </div>

        <div className="rounded-medium border border-border bg-background p-3.5">
          <div className="flex items-center justify-between gap-4">
            <div>
              <span className="block font-semibold text-foreground">
                Client-Enforced Read-Only Mode
              </span>
              <span className="text-[11px] text-muted-foreground">
                When enabled, outbound invitations and Gmail alerts are blocked (HTTP 403).
              </span>
            </div>
            <button
              type="button"
              role="switch"
              aria-checked={isReadOnly}
              aria-label="Toggle Read-Only Mode"
              onClick={handleToggleReadOnly}
              disabled={!canManage || toggleReadOnly.isPending}
              className={`focus:outline-none transition-colors ${
                !canManage ? "cursor-not-allowed opacity-60" : "cursor-pointer"
              }`}
            >
              {isReadOnly ? (
                <ToggleRight className="h-7 w-7 text-primary" aria-hidden="true" />
              ) : (
                <ToggleLeft className="h-7 w-7 text-muted-foreground" aria-hidden="true" />
              )}
            </button>
          </div>
        </div>

        <div className="border-b border-border pb-3">
          <span className="mb-1.5 block text-[11px] text-muted-foreground">
            ADR-006 Approved Least-Privilege Scopes
          </span>
          <div className="flex flex-wrap gap-1.5">
            {["gmail.send", "drive.file", "calendar.events"].map((scope) => (
              <span
                key={scope}
                className="inline-flex items-center gap-1 rounded border border-success/30 bg-success/10 px-2 py-0.5 font-mono text-[11px] text-success"
              >
                <CheckCircle2 className="h-3 w-3 text-success" aria-hidden="true" />
                {scope}
              </span>
            ))}
          </div>
        </div>

        <div className="flex flex-wrap items-center justify-between gap-2 pb-1">
          <span className="font-mono text-[11px] text-destructive">
            Prohibited: gmail.readonly, gmail.modify, mail.google.com
          </span>
          <button
            type="button"
            onClick={handleRefreshToken}
            disabled={!canManage || refreshConnector.isPending}
            className="inline-flex items-center gap-1.5 rounded border border-border bg-background px-3 py-1.5 text-xs font-medium text-foreground hover:bg-muted disabled:opacity-50"
          >
            <RefreshCw
              className={`h-3.5 w-3.5 ${refreshConnector.isPending ? "animate-spin" : ""}`}
              aria-hidden="true"
            />
            {refreshConnector.isPending ? "Refreshing..." : "Refresh Token"}
          </button>
        </div>

        {!canManage && (
          <p className="flex items-center gap-1 text-[11px] italic text-muted-foreground">
            <Lock className="h-3 w-3" aria-hidden="true" />
            Verified Owner, Manager, or HR Head role required to modify connector settings.
          </p>
        )}
      </>
    );
  };

  return (
    <div className="space-y-6">
      {actionError && (
        <div
          role="alert"
          className="flex items-center justify-between rounded-medium border border-destructive/30 bg-destructive/10 px-4 py-3 text-xs text-destructive"
        >
          <span className="font-medium">{actionError}</span>
          <button
            type="button"
            onClick={() => setActionError(null)}
            className="font-semibold text-destructive hover:underline"
          >
            Dismiss
          </button>
        </div>
      )}

      {actionSuccess && (
        <div
          role="status"
          aria-live="polite"
          className="flex items-center gap-2 rounded-medium border border-success/30 bg-success/10 px-4 py-3 text-xs font-medium text-success"
        >
          <CheckCircle2 className="h-4 w-4 text-success shrink-0" aria-hidden="true" />
          <span>{actionSuccess}</span>
        </div>
      )}

      <Card className="border border-border bg-card shadow-sm">
        <CardHeader>
          <div className="flex flex-wrap items-center justify-between gap-2 mb-1">
            <div className="flex items-center gap-3">
              <div className="flex h-10 w-10 items-center justify-center rounded-medium bg-primary/10">
                <Mail className="h-5 w-5 text-primary" aria-hidden="true" />
              </div>
              <div>
                <CardTitle className="text-base text-foreground">
                  Step 1 — Google Workspace Connector (ADR 006)
                </CardTitle>
                <CardDescription className="text-xs text-muted-foreground">
                  Verify least-privilege Google OAuth scopes for outbound emails, Drive vaults, and
                  Sheets sync.
                </CardDescription>
              </div>
            </div>
            <div className="flex items-center gap-2">
              {connector?.is_read_only && (
                <Badge
                  variant="outline"
                  className="border-info bg-info/10 text-primary font-medium"
                >
                  Read-Only Active
                </Badge>
              )}
              {connector?.status === "connected" && <Badge variant="success">Connected</Badge>}
              {connector?.status === "needs_reconnect" && (
                <Badge variant="warning">Needs Reconnect</Badge>
              )}
              {connector?.status === "revoked" && (
                <Badge
                  variant="outline"
                  className="border-destructive/30 bg-destructive/10 text-destructive"
                >
                  Revoked
                </Badge>
              )}
            </div>
          </div>
        </CardHeader>
        <CardContent className="space-y-4 text-xs text-muted-foreground">
          {renderContent()}
        </CardContent>
      </Card>

      <div className="flex items-center justify-end pt-2">
        <Button
          type="button"
          onClick={onSaveAndContinue}
          disabled={isSavingStep || !canManage}
          className="bg-primary text-primary-foreground hover:bg-primary-hover inline-flex items-center gap-2"
        >
          {isSavingStep ? "Saving Step 1..." : "Save & Continue to Policies"}
          <ArrowRight className="h-4 w-4" aria-hidden="true" />
        </Button>
      </div>
    </div>
  );
}
