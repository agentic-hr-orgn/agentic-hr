"use client";

import * as React from "react";
import { XCircle } from "lucide-react";
import { cn } from "@/lib/utils";

export interface ErrorSummaryItem {
  fieldId?: string;
  label?: string;
  message: string;
}

export interface ErrorSummaryProps {
  items: ErrorSummaryItem[];
  submitAttempt: number;
  className?: string;
}

export function ErrorSummary({ items, submitAttempt, className }: ErrorSummaryProps) {
  const summaryRef = React.useRef<HTMLDivElement | null>(null);
  const headingId = React.useId();

  React.useEffect(() => {
    if (submitAttempt > 0 && items.length > 0) {
      summaryRef.current?.focus();
    }
  }, [submitAttempt, items.length]);

  if (items.length === 0) {
    return null;
  }

  const headingText =
    items.length === 1 ? "Please fix 1 error" : `Please fix ${items.length} errors`;

  const handleJump = (fieldId: string) => {
    const el = document.getElementById(fieldId);
    if (el instanceof HTMLElement) {
      el.focus();
      el.scrollIntoView?.({ block: "center" });
    }
  };

  return (
    <div
      ref={summaryRef}
      role="alert"
      tabIndex={-1}
      aria-labelledby={headingId}
      className={cn(
        "rounded-small border border-destructive/40 bg-destructive/10 p-3 text-xs text-destructive focus:outline-none focus-visible:ring-2 focus-visible:ring-destructive",
        className
      )}
    >
      <div className="flex items-center gap-2 font-semibold">
        <XCircle className="h-4 w-4 shrink-0" aria-hidden="true" />
        <h3 id={headingId}>{headingText}</h3>
      </div>
      <ul className="mt-2 list-disc space-y-1 pl-6">
        {items.map((item, idx) => (
          <li key={`${item.fieldId ?? "form"}-${idx}`}>
            {item.fieldId ? (
              <button
                type="button"
                onClick={() => handleJump(item.fieldId!)}
                className="text-left font-medium underline underline-offset-2 hover:opacity-80 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-destructive"
              >
                {item.label ? `${item.label}: ` : ""}
                {item.message}
              </button>
            ) : (
              <span>{item.message}</span>
            )}
          </li>
        ))}
      </ul>
    </div>
  );
}
