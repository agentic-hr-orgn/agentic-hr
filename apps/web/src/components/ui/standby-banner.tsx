"use client";

import React from "react";
import { AlertTriangle, RefreshCw } from "lucide-react";

interface StandbyBannerProps {
  title?: string;
  message: string;
  onRetry?: () => void;
  isRetrying?: boolean;
}

export function StandbyBanner({
  title = "FastAPI Backend in Standby Mode",
  message,
  onRetry,
  isRetrying = false,
}: StandbyBannerProps) {
  return (
    <div
      role="status"
      aria-live="polite"
      className="flex flex-col sm:flex-row sm:items-center justify-between gap-3 rounded-medium border border-warning/30 bg-warning/10 px-4 py-3 text-xs text-warning shadow-sm"
    >
      <div className="flex items-start sm:items-center gap-2.5">
        <AlertTriangle className="h-4 w-4 text-warning flex-shrink-0 mt-0.5 sm:mt-0" />
        <div>
          <span className="font-bold text-foreground mr-1.5">{title}:</span>
          <span>{message}</span>
        </div>
      </div>
      {onRetry && (
        <button
          type="button"
          onClick={onRetry}
          disabled={isRetrying}
          className="inline-flex items-center justify-center gap-1.5 rounded-small border border-primary/30 bg-card px-3 py-1.5 text-xs font-semibold text-primary hover:bg-muted transition-colors disabled:opacity-60 flex-shrink-0"
        >
          <RefreshCw className={`h-3.5 w-3.5 ${isRetrying ? "animate-spin" : ""}`} />
          {isRetrying ? "Retrying..." : "Retry"}
        </button>
      )}
    </div>
  );
}
