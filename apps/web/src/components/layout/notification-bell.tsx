"use client";

import React, { useId, useState } from "react";
import { AlertTriangle, Bell, CheckCheck, Info, RefreshCw, ShieldAlert, X } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { useAccess } from "@/hooks/use-access";
import { useBackendStatus } from "@/hooks/use-backend-status";
import { useFormatters } from "@/hooks/use-formatters";
import { useHydrated } from "@/hooks/use-hydrated";
import {
  useMarkAllNotificationsRead,
  useMarkNotificationRead,
  useNotifications,
  useTriggerExpiryScan,
} from "@/hooks/use-notifications";
import { isOfflineError } from "@/lib/api-request";

export function NotificationBell() {
  const titleId = useId();

  const hydrated = useHydrated();
  const { isOffline: isBackendOffline } = useBackendStatus();
  const access = useAccess();
  const { formatDateTime } = useFormatters();
  const { data, isLoading, error } = useNotifications({ limit: 20 });
  const markRead = useMarkNotificationRead();
  const markAllRead = useMarkAllNotificationsRead();
  const triggerScan = useTriggerExpiryScan();

  const [isOpen, setIsOpen] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);
  const [actionSuccess, setActionSuccess] = useState<string | null>(null);

  const isOffline = hydrated && (isBackendOffline || isOfflineError(error));
  const unreadCount = hydrated && !isOffline ? (data?.unread_count ?? 0) : 0;
  const items = hydrated ? (data?.items ?? []) : [];

  const canTriggerScan = hydrated && access.isHrAdmin;

  const handleMarkItemRead = async (notificationId: string) => {
    setActionError(null);
    try {
      await markRead.mutateAsync(notificationId);
    } catch (err: unknown) {
      setActionError(err instanceof Error ? err.message : "Failed to mark notification read.");
    }
  };

  const handleMarkAllRead = async () => {
    setActionError(null);
    setActionSuccess(null);
    try {
      const res = await markAllRead.mutateAsync();
      setActionSuccess(`Marked ${res.updated} notification(s) as read.`);
    } catch (err: unknown) {
      setActionError(err instanceof Error ? err.message : "Failed to mark all notifications read.");
    }
  };

  const handleTriggerScan = async () => {
    setActionError(null);
    setActionSuccess(null);
    try {
      const summary = await triggerScan.mutateAsync(undefined);
      setActionSuccess(
        `Scan complete: ${summary.alerts_created} new alert(s), ${summary.emails_sent} email(s) sent.`
      );
    } catch (err: unknown) {
      setActionError(err instanceof Error ? err.message : "Failed to run expiry scan.");
    }
  };

  const renderSeverityIcon = (severity: string) => {
    if (severity === "critical") {
      return (
        <ShieldAlert className="h-4 w-4 text-destructive shrink-0 mt-0.5" aria-hidden="true" />
      );
    }
    if (severity === "warning") {
      return <AlertTriangle className="h-4 w-4 text-warning shrink-0 mt-0.5" aria-hidden="true" />;
    }
    return <Info className="h-4 w-4 text-primary shrink-0 mt-0.5" aria-hidden="true" />;
  };

  return (
    <div className="relative shrink-0">
      <Popover
        modal={false}
        open={isOpen}
        onOpenChange={(nextOpen) => {
          if (nextOpen) {
            setActionError(null);
            setActionSuccess(null);
          }
          setIsOpen(nextOpen);
        }}
      >
        <PopoverTrigger asChild>
          <button
            type="button"
            aria-label={unreadCount > 0 ? `Notifications (${unreadCount} unread)` : "Notifications"}
            aria-haspopup="dialog"
            aria-expanded={isOpen}
            className="relative flex h-8 w-8 items-center justify-center rounded-small border border-border bg-background text-foreground hover:bg-muted transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            <Bell className="h-4 w-4" aria-hidden="true" />
          </button>
        </PopoverTrigger>
        {unreadCount > 0 && (
          <span
            data-testid="notification-unread-badge"
            aria-hidden="true"
            className="pointer-events-none absolute -top-1.5 -right-1.5 inline-flex min-w-[18px] items-center justify-center rounded-full bg-destructive px-1 py-0.5 text-[10px] font-bold leading-none text-destructive-foreground"
          >
            {unreadCount > 99 ? "99+" : unreadCount}
          </span>
        )}

        <PopoverContent
          align="end"
          role="dialog"
          aria-labelledby={titleId}
          className="w-80 sm:w-96 p-0 bg-card text-card-foreground shadow-xl overflow-hidden"
        >
          {/* Header */}
          <div className="flex items-center justify-between border-b border-border bg-background px-4 py-3">
            <div className="flex items-center gap-2">
              <h3 id={titleId} className="text-xs font-bold text-foreground">
                Notifications
              </h3>
              {unreadCount > 0 && (
                <Badge variant="primary" className="text-[10px]">
                  {unreadCount} unread
                </Badge>
              )}
            </div>
            <button
              type="button"
              onClick={() => setIsOpen(false)}
              aria-label="Close notifications panel"
              className="rounded p-1 text-muted-foreground hover:bg-accent/70 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              <X className="h-3.5 w-3.5" aria-hidden="true" />
            </button>
          </div>

          {/* Controls */}
          <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border px-4 py-2 text-[11px]">
            <button
              type="button"
              onClick={() => void handleMarkAllRead()}
              disabled={unreadCount === 0 || markAllRead.isPending}
              className="inline-flex items-center gap-1 font-semibold text-primary hover:underline disabled:cursor-not-allowed disabled:opacity-50"
            >
              <CheckCheck className="h-3.5 w-3.5" aria-hidden="true" />
              Mark all read
            </button>

            {canTriggerScan && (
              <button
                type="button"
                onClick={() => void handleTriggerScan()}
                disabled={triggerScan.isPending}
                className="inline-flex items-center gap-1 rounded border border-border bg-background px-2 py-1 font-semibold text-foreground hover:bg-muted disabled:opacity-50"
              >
                <RefreshCw
                  className={`h-3 w-3 ${triggerScan.isPending ? "animate-spin" : ""}`}
                  aria-hidden="true"
                />
                {triggerScan.isPending ? "Scanning..." : "Run Expiry Scan"}
              </button>
            )}
          </div>

          {actionError && (
            <div
              role="alert"
              className="border-b border-destructive/30 bg-destructive/10 px-4 py-2 text-[11px] font-medium text-destructive"
            >
              {actionError}
            </div>
          )}

          {actionSuccess && (
            <div
              role="status"
              aria-live="polite"
              className="border-b border-success/30 bg-success/10 px-4 py-2 text-[11px] font-medium text-success"
            >
              {actionSuccess}
            </div>
          )}

          {/* List Body */}
          <div
            tabIndex={0}
            role="region"
            aria-label="Notifications list"
            className="max-h-80 overflow-y-auto overscroll-contain divide-y divide-border focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            {isOffline ? (
              <div className="p-5 text-center text-xs text-muted-foreground">
                Can&apos;t reach the server. Showing nothing rather than stale notifications.
              </div>
            ) : error ? (
              <div role="alert" className="p-4 text-xs text-destructive">
                {error.message}
              </div>
            ) : isLoading ? (
              <div className="p-4 space-y-2 animate-pulse" aria-busy="true">
                <div className="h-12 rounded bg-muted" />
                <div className="h-12 rounded bg-muted" />
              </div>
            ) : items.length === 0 ? (
              <div className="p-6 text-center text-xs text-muted-foreground">
                You are all caught up — no notifications yet.
              </div>
            ) : (
              items.map((item) => (
                <button
                  key={item.id}
                  type="button"
                  onClick={() => void handleMarkItemRead(item.id)}
                  className={`flex w-full items-start gap-2.5 px-4 py-3 text-left text-xs transition-colors hover:bg-muted ${
                    !item.is_read ? "bg-primary/5" : "bg-card"
                  }`}
                >
                  {renderSeverityIcon(item.severity)}
                  <div className="min-w-0 flex-1 space-y-1">
                    <div className="flex items-center justify-between gap-2">
                      <span
                        className={`truncate font-semibold ${
                          item.is_read ? "text-muted-foreground" : "text-foreground"
                        }`}
                      >
                        {item.title}
                      </span>
                      {!item.is_read && (
                        <span
                          className="h-2 w-2 shrink-0 rounded-full bg-primary"
                          aria-label="Unread"
                        />
                      )}
                    </div>
                    <p className="text-[11px] text-muted-foreground line-clamp-2">{item.message}</p>
                    <div className="flex items-center justify-between gap-2 text-[10px] text-muted-foreground">
                      <Badge
                        variant={
                          item.severity === "critical"
                            ? "outline"
                            : item.severity === "warning"
                              ? "warning"
                              : "primary"
                        }
                        className={`text-[9px] px-1.5 py-0 ${
                          item.severity === "critical"
                            ? "border-destructive/30 bg-destructive/10 text-destructive"
                            : ""
                        }`}
                      >
                        {item.severity}
                      </Badge>
                      <span>{formatDateTime(item.created_at)}</span>
                    </div>
                  </div>
                </button>
              ))
            )}
          </div>
        </PopoverContent>
      </Popover>
    </div>
  );
}
