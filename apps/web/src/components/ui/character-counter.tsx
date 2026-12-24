"use client";

import * as React from "react";
import { cn } from "@/lib/utils";

export interface CharacterCounterProps {
  id?: string;
  current: number;
  max: number;
  className?: string;
}

export function CharacterCounter({ id, current, max, className }: CharacterCounterProps) {
  const isOver = current > max;
  const isWarning = !isOver && max > 0 && current / max >= 0.9;

  return (
    <span
      id={id}
      role={isOver ? "alert" : undefined}
      aria-live={isOver ? "assertive" : isWarning ? "polite" : "off"}
      className={cn(
        "text-[11px] tabular-nums",
        isOver
          ? "font-semibold text-destructive"
          : isWarning
            ? "font-medium text-warning"
            : "text-muted-foreground",
        className
      )}
    >
      {current.toLocaleString("en-US")} / {max.toLocaleString("en-US")}
    </span>
  );
}
