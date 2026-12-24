"use client";

import React from "react";
import {
  AlertTriangle,
  Loader2,
  PauseCircle,
  PlugZap,
  ShieldAlert,
  Unplug,
  WifiOff,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { DEFAULT_OFFLINE_MESSAGE } from "@/components/ui/offline-banner";

export type StatePanelVariant =
  "loading" | "offline" | "http_error" | "not_connected" | "needs_reconnect" | "revoked" | "paused";

export interface StatePanelProps {
  variant: StatePanelVariant;
  title?: string;
  description?: string;
  statusCode?: number;
  errorCode?: string;
  actionLabel?: string;
  onAction?: () => void;
  actionDisabled?: boolean;
  actionLoading?: boolean;
}

const DEFAULT_META: Record<
  StatePanelVariant,
  {
    title: string;
    description: string;
    role: "status" | "alert";
    containerClass: string;
    iconClass: string;
    badgeLabel: string;
    badgeVariant: "outline" | "warning" | "primary" | "secondary" | "success";
  }
> = {
  loading: {
    title: "Loading live status...",
    description: "Checking authoritative state from FastAPI.",
    role: "status",
    containerClass: "border-border bg-muted/40 text-foreground",
    iconClass: "text-muted-foreground animate-spin",
    badgeLabel: "Loading",
    badgeVariant: "secondary",
  },
  offline: {
    title: "Can't reach the server",
    description: DEFAULT_OFFLINE_MESSAGE,
    role: "alert",
    containerClass: "border-warning/30 bg-warning/10 text-foreground",
    iconClass: "text-warning",
    badgeLabel: "Offline",
    badgeVariant: "warning",
  },
  http_error: {
    title: "Request failed",
    description: "The server returned an error response.",
    role: "alert",
    containerClass: "border-destructive/30 bg-destructive/10 text-foreground",
    iconClass: "text-destructive",
    badgeLabel: "Error",
    badgeVariant: "outline",
  },
  not_connected: {
    title: "Not Connected",
    description:
      "Connect Google Workspace to enable least-privilege Gmail, Drive, and Calendar integrations.",
    role: "status",
    containerClass: "border-border bg-background text-foreground",
    iconClass: "text-primary",
    badgeLabel: "Not Connected",
    badgeVariant: "outline",
  },
  needs_reconnect: {
    title: "Needs Reconnect",
    description:
      "Authentication expired (401 / invalid_grant). Outbound jobs are paused until re-authorized.",
    role: "alert",
    containerClass: "border-warning/30 bg-warning/10 text-foreground",
    iconClass: "text-warning",
    badgeLabel: "Needs Reconnect",
    badgeVariant: "warning",
  },
  revoked: {
    title: "Connector Revoked",
    description:
      "This Google Workspace connection was disconnected and revoked. Reconnect to resume automated workflows.",
    role: "alert",
    containerClass: "border-destructive/30 bg-destructive/10 text-foreground",
    iconClass: "text-destructive",
    badgeLabel: "Revoked",
    badgeVariant: "outline",
  },
  paused: {
    title: "Jobs Paused",
    description:
      "Background connector jobs are currently paused. Resume or reconnect once the issue is resolved.",
    role: "alert",
    containerClass: "border-warning/30 bg-warning/10 text-foreground",
    iconClass: "text-warning",
    badgeLabel: "Paused",
    badgeVariant: "warning",
  },
};

export function StatePanel({
  variant,
  title,
  description,
  statusCode,
  errorCode,
  actionLabel,
  onAction,
  actionDisabled = false,
  actionLoading = false,
}: StatePanelProps) {
  const meta = DEFAULT_META[variant];
  const resolvedTitle = title ?? meta.title;
  const resolvedDescription = description ?? meta.description;

  const renderIcon = () => {
    switch (variant) {
      case "loading":
        return <Loader2 className={`h-5 w-5 shrink-0 ${meta.iconClass}`} aria-hidden="true" />;
      case "offline":
        return <WifiOff className={`h-5 w-5 shrink-0 ${meta.iconClass}`} aria-hidden="true" />;
      case "http_error":
        return <ShieldAlert className={`h-5 w-5 shrink-0 ${meta.iconClass}`} aria-hidden="true" />;
      case "not_connected":
        return <PlugZap className={`h-5 w-5 shrink-0 ${meta.iconClass}`} aria-hidden="true" />;
      case "needs_reconnect":
        return (
          <AlertTriangle className={`h-5 w-5 shrink-0 ${meta.iconClass}`} aria-hidden="true" />
        );
      case "revoked":
        return <Unplug className={`h-5 w-5 shrink-0 ${meta.iconClass}`} aria-hidden="true" />;
      case "paused":
        return <PauseCircle className={`h-5 w-5 shrink-0 ${meta.iconClass}`} aria-hidden="true" />;
    }
  };

  return (
    <div
      role={meta.role}
      aria-live={meta.role === "status" ? "polite" : "assertive"}
      aria-busy={variant === "loading" ? true : undefined}
      className={`rounded-medium border p-4 shadow-sm ${meta.containerClass}`}
    >
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3">
        <div className="flex items-start gap-3">
          {renderIcon()}
          <div className="space-y-1">
            <div className="flex flex-wrap items-center gap-2">
              <p className="text-xs font-bold text-foreground">{resolvedTitle}</p>
              <Badge
                variant={meta.badgeVariant}
                className={
                  variant === "http_error" || variant === "revoked"
                    ? "border-destructive/30 bg-destructive/10 text-destructive text-[10px]"
                    : "text-[10px]"
                }
              >
                {variant === "http_error" && statusCode
                  ? `HTTP ${statusCode}${errorCode ? ` · ${errorCode}` : ""}`
                  : meta.badgeLabel}
              </Badge>
            </div>
            <p className="text-xs text-muted-foreground">{resolvedDescription}</p>
          </div>
        </div>

        {actionLabel && onAction && (
          <Button
            type="button"
            variant={
              variant === "not_connected" || variant === "needs_reconnect" ? "primary" : "outline"
            }
            size="sm"
            onClick={onAction}
            disabled={actionDisabled || actionLoading}
            className="shrink-0"
          >
            {actionLoading ? "Working..." : actionLabel}
          </Button>
        )}
      </div>
    </div>
  );
}
