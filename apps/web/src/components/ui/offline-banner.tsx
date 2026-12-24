"use client";

import React from "react";
import { RefreshCw, WifiOff } from "lucide-react";
import { Button } from "@/components/ui/button";

export const DEFAULT_OFFLINE_MESSAGE =
  "Can't reach the server. Showing nothing rather than stale or sample data.";

export interface OfflineBannerProps {
  title?: string;
  message?: string;
  onRetry?: () => void;
  isRetrying?: boolean;
}

export function OfflineBanner({
  title = "Backend Offline",
  message = DEFAULT_OFFLINE_MESSAGE,
  onRetry,
  isRetrying = false,
}: OfflineBannerProps) {
  return (
    <div
      role="alert"
      className="flex flex-col sm:flex-row sm:items-center justify-between gap-3 rounded-medium border border-warning/30 bg-warning/10 px-4 py-3 text-xs text-warning shadow-sm"
    >
      <div className="flex items-start sm:items-center gap-2.5">
        <WifiOff className="h-4 w-4 text-warning shrink-0 mt-0.5 sm:mt-0" aria-hidden="true" />
        <div>
          <span className="font-bold text-foreground mr-1.5">{title}:</span>
          <span className="text-foreground/90">{message}</span>
        </div>
      </div>
      {onRetry && (
        <Button
          type="button"
          variant="outline"
          size="sm"
          onClick={onRetry}
          disabled={isRetrying}
          className="h-8 shrink-0 gap-1.5 border-primary/30 bg-card text-xs font-semibold text-primary hover:bg-muted"
        >
          <RefreshCw
            className={`h-3.5 w-3.5 ${isRetrying ? "animate-spin" : ""}`}
            aria-hidden="true"
          />
          {isRetrying ? "Retrying..." : "Retry"}
        </Button>
      )}
    </div>
  );
}
