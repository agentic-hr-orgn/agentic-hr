"use client";

import { useEffect, useLayoutEffect, useRef } from "react";
import { ApiHttpError } from "@/lib/api-request";

const useIsomorphicLayoutEffect = typeof window !== "undefined" ? useLayoutEffect : useEffect;

export interface ParseDecimalOptions {
  min?: number;
  max?: number;
  decimals?: number;
  label?: string;
}

export type ParseDecimalResult =
  { ok: true; value: number; normalized: string } | { ok: false; message: string };

const STRICT_DECIMAL_RE = /^-?\d+(?:\.\d+)?$/;

/**
 * Strictly parses a numeric string without silent coercion.
 * Rejects empty strings, whitespace-only values, locale commas, scientific notation (`1e3`),
 * `NaN`, `Infinity`, bare dots, excess fractional precision, and out-of-range values.
 */
export function parseDecimal(raw: string, options: ParseDecimalOptions = {}): ParseDecimalResult {
  const label = options.label ?? "Value";
  const trimmed = raw.trim();

  if (!trimmed) {
    return { ok: false, message: `${label} is required.` };
  }
  if (trimmed.includes(",")) {
    return { ok: false, message: `${label} cannot include commas. Use a dot for decimals.` };
  }
  if (!STRICT_DECIMAL_RE.test(trimmed)) {
    return { ok: false, message: `${label} must be a valid plain number.` };
  }

  const parts = trimmed.split(".");
  if (options.decimals !== undefined) {
    const fracLen = parts[1]?.length ?? 0;
    if (options.decimals === 0 && fracLen > 0) {
      return { ok: false, message: `${label} must be a whole number.` };
    }
    if (fracLen > options.decimals) {
      return {
        ok: false,
        message: `${label} can have at most ${options.decimals} decimal places.`,
      };
    }
  }

  const parsed = Number(trimmed);
  if (!Number.isFinite(parsed)) {
    return { ok: false, message: `${label} must be a finite number.` };
  }
  if (options.min !== undefined && parsed < options.min) {
    return { ok: false, message: `${label} must be at least ${options.min}.` };
  }
  if (options.max !== undefined && parsed > options.max) {
    return { ok: false, message: `${label} must be at most ${options.max}.` };
  }

  return { ok: true, value: parsed, normalized: trimmed };
}

export interface MappedServerErrors<TField extends string> {
  fieldErrors: Partial<Record<TField, string>>;
  formErrors: string[];
}

function stripPydanticPrefix(message: string): string {
  return message.replace(/^Value error,\s*/i, "").trim();
}

function extractFieldKey(rawField: string): string {
  const segments = rawField
    .split(/\s*->\s*|\./)
    .map((s) => s.trim())
    .filter(Boolean);
  return segments[segments.length - 1] ?? rawField.trim();
}

/**
 * Maps FastAPI HTTP 400/422 validation responses (both unified `{ error: { details } }` and
 * standard Pydantic `{ detail: [...] | string }`) into typed field errors and unmapped form errors.
 */
export function mapServerErrors<TField extends string>(
  body: unknown,
  fieldNames: readonly TField[]
): MappedServerErrors<TField> {
  const fieldErrors: Partial<Record<TField, string>> = {};
  const formErrors: string[] = [];
  const allowed = new Set<string>(fieldNames);

  if (!body || typeof body !== "object") {
    return { fieldErrors, formErrors };
  }

  const record = body as Record<string, unknown>;
  const errObj =
    record.error && typeof record.error === "object" && !Array.isArray(record.error)
      ? (record.error as Record<string, unknown>)
      : null;

  const pushMapped = (rawKey: string | null, rawMsg: string) => {
    const cleaned = stripPydanticPrefix(rawMsg);
    if (!cleaned) return;
    if (rawKey && allowed.has(rawKey)) {
      fieldErrors[rawKey as TField] = cleaned;
    } else if (!formErrors.includes(cleaned)) {
      formErrors.push(cleaned);
    }
  };

  if (Array.isArray(errObj?.details)) {
    for (const item of errObj.details) {
      if (!item || typeof item !== "object") continue;
      const entry = item as Record<string, unknown>;
      const rawField = typeof entry.field === "string" ? extractFieldKey(entry.field) : null;
      const rawMsg = typeof entry.message === "string" ? entry.message : "";
      pushMapped(rawField, rawMsg);
    }
  }

  if (Array.isArray(record.detail)) {
    for (const item of record.detail) {
      if (!item || typeof item !== "object") continue;
      const entry = item as Record<string, unknown>;
      const loc = Array.isArray(entry.loc) ? entry.loc : [];
      const lastLoc = loc.length > 0 ? String(loc[loc.length - 1]) : null;
      const rawMsg = typeof entry.msg === "string" ? entry.msg : "";
      pushMapped(lastLoc, rawMsg);
    }
  } else if (typeof record.detail === "string") {
    pushMapped(null, record.detail);
  }

  if (Object.keys(fieldErrors).length === 0 && formErrors.length === 0) {
    if (typeof errObj?.message === "string") {
      pushMapped(null, errObj.message);
    } else if (typeof record.message === "string") {
      pushMapped(null, record.message);
    }
  }

  return { fieldErrors, formErrors };
}

/**
 * Convenience wrapper extracting `ApiHttpError.body` before calling `mapServerErrors`.
 */
export function mapErrorToForm<TField extends string>(
  err: unknown,
  fieldNames: readonly TField[],
  fallbackMessage: string
): MappedServerErrors<TField> {
  if (err instanceof ApiHttpError && err.body) {
    const mapped = mapServerErrors(err.body, fieldNames);
    if (Object.keys(mapped.fieldErrors).length > 0 || mapped.formErrors.length > 0) {
      return mapped;
    }
  }
  const msg = err instanceof Error && err.message ? err.message : fallbackMessage;
  return { fieldErrors: {}, formErrors: [msg] };
}

/**
 * Captures the element that held focus before a controlled overlay opened (in
 * `useIsomorphicLayoutEffect`, before child Radix `FocusScope` effects shift focus) and restores
 * focus in `useEffect` cleanup (after the overlay detaches and `aria-hidden` is removed).
 */
export function useReturnFocus(
  isOpen: boolean,
  explicitTriggerRef?: React.RefObject<HTMLElement | null>
): void {
  const capturedRef = useRef<HTMLElement | null>(null);

  useIsomorphicLayoutEffect(() => {
    if (!isOpen || typeof document === "undefined") {
      return;
    }
    capturedRef.current =
      explicitTriggerRef?.current ??
      (document.activeElement instanceof HTMLElement ? document.activeElement : null);
  }, [isOpen, explicitTriggerRef]);

  useEffect(() => {
    if (!isOpen || typeof document === "undefined") {
      return;
    }
    const triggerEl = explicitTriggerRef?.current ?? capturedRef.current;
    return () => {
      if (triggerEl && document.contains(triggerEl)) {
        triggerEl.focus();
      }
    };
  }, [isOpen, explicitTriggerRef]);
}
