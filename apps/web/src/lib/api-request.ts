export const DEFAULT_API_TIMEOUT_MS = 30_000;
export const UPLOAD_DOWNLOAD_TIMEOUT_MS = 120_000;
export const HEALTH_CHECK_TIMEOUT_MS = 10_000;
export const BLOB_REVOKE_DELAY_MS = 60_000;

export interface ApiRequestOptions {
  timeoutMs?: number;
}

export type ApiRequestResult<T> =
  | { kind: "live"; status: number; data: T }
  | {
      kind: "http_error";
      status: number;
      code: string;
      message: string;
      body: Record<string, unknown> | null;
    }
  | { kind: "offline"; error: unknown };

export class ApiHttpError extends Error {
  public readonly status: number;
  public readonly code: string;
  public readonly body: Record<string, unknown> | null;

  constructor(
    status: number,
    code: string,
    message: string,
    body: Record<string, unknown> | null = null
  ) {
    super(message);
    this.name = "ApiHttpError";
    this.status = status;
    this.code = code;
    this.body = body;
  }
}

export class ApiOfflineError extends Error {
  constructor(message = "OFFLINE: FastAPI backend is currently unreachable.") {
    super(message);
    this.name = "ApiOfflineError";
  }
}

export class ApiTimeoutError extends ApiOfflineError {
  public readonly timeoutMs: number;

  constructor(timeoutMs: number = DEFAULT_API_TIMEOUT_MS) {
    const seconds = Math.max(1, Math.round(timeoutMs / 1000));
    super(`OFFLINE: request timed out after ${seconds} s`);
    this.name = "ApiTimeoutError";
    this.timeoutMs = timeoutMs;
  }
}

export function isTimeoutError(err: unknown): err is ApiTimeoutError {
  return err instanceof ApiTimeoutError || (err instanceof Error && err.name === "ApiTimeoutError");
}

export function isAbortError(err: unknown): boolean {
  if (isTimeoutError(err)) return false;
  return err instanceof Error && err.name === "AbortError";
}

export function isOfflineError(err: unknown): boolean {
  return (
    err instanceof ApiOfflineError || (err instanceof Error && err.message.startsWith("OFFLINE:"))
  );
}

export interface TimedSignalHandle {
  signal: AbortSignal;
  didTimeout: () => boolean;
  cleanup: () => void;
}

/**
 * Combines an optional caller AbortSignal with an internal timeout AbortController.
 * Always invoke `cleanup()` in a `finally` block so timers and listeners never leak.
 */
export function createTimedSignal(
  callerSignal?: AbortSignal | null,
  timeoutMs: number = DEFAULT_API_TIMEOUT_MS
): TimedSignalHandle {
  const timeoutController = new AbortController();
  let timedOut = false;

  const timerId = setTimeout(() => {
    timedOut = true;
    timeoutController.abort(new ApiTimeoutError(timeoutMs));
  }, timeoutMs);

  let bridgeController: AbortController | null = null;
  let onCallerAbort: (() => void) | null = null;
  let onTimeoutAbort: (() => void) | null = null;
  let signal: AbortSignal;

  if (!callerSignal) {
    signal = timeoutController.signal;
  } else if (typeof AbortSignal !== "undefined" && typeof AbortSignal.any === "function") {
    signal = AbortSignal.any([callerSignal, timeoutController.signal]);
  } else {
    bridgeController = new AbortController();
    const bridge = bridgeController;

    if (callerSignal.aborted) {
      bridge.abort(callerSignal.reason);
    } else {
      onCallerAbort = () => bridge.abort(callerSignal.reason);
      callerSignal.addEventListener("abort", onCallerAbort, { once: true });
    }

    if (timeoutController.signal.aborted) {
      bridge.abort(timeoutController.signal.reason);
    } else {
      onTimeoutAbort = () => bridge.abort(timeoutController.signal.reason);
      timeoutController.signal.addEventListener("abort", onTimeoutAbort, { once: true });
    }

    signal = bridge.signal;
  }

  const cleanup = () => {
    clearTimeout(timerId);
    if (callerSignal && onCallerAbort) {
      callerSignal.removeEventListener("abort", onCallerAbort);
    }
    if (onTimeoutAbort) {
      timeoutController.signal.removeEventListener("abort", onTimeoutAbort);
    }
  };

  return {
    signal,
    didTimeout: () => timedOut,
    cleanup,
  };
}

export function extractApiError(
  body: Record<string, unknown> | null,
  status: number,
  fallbackPrefix = "Request failed"
): { code: string; message: string } {
  const errObj =
    body && typeof body.error === "object" && body.error !== null
      ? (body.error as Record<string, unknown>)
      : null;

  const code =
    (typeof errObj?.code === "string" && errObj.code) ||
    (typeof body?.code === "string" && body.code) ||
    `HTTP_${status}`;

  const message =
    (typeof errObj?.message === "string" && errObj.message) ||
    (typeof body?.detail === "string" && body.detail) ||
    (typeof body?.message === "string" && body.message) ||
    `${fallbackPrefix} (HTTP ${status})`;

  return { code, message };
}

/**
 * Executes a JSON HTTP request against FastAPI with timeout + abort propagation,
 * discriminating cleanly between:
 * - "live": HTTP 2xx with parsed JSON body
 * - "http_error": Server reached but returned 4xx/5xx (parsed from unified {error:{code,message}} contract)
 * - "offline": Network / CORS / timeout / abort failure where no response completed
 */
export async function apiRequest<T>(
  url: string,
  init?: RequestInit,
  fallbackPrefix = "Request failed",
  options?: ApiRequestOptions
): Promise<ApiRequestResult<T>> {
  const timeoutMs = options?.timeoutMs ?? DEFAULT_API_TIMEOUT_MS;
  const timed = createTimedSignal(init?.signal ?? null, timeoutMs);

  try {
    let res: Response;
    try {
      res = await fetch(url, {
        ...init,
        signal: timed.signal,
      });
    } catch (err: unknown) {
      if (timed.didTimeout()) {
        return { kind: "offline", error: new ApiTimeoutError(timeoutMs) };
      }
      return { kind: "offline", error: err };
    }

    let parsedBody: unknown = null;
    try {
      if (typeof res.json === "function") {
        parsedBody = await res.json();
      }
    } catch (err: unknown) {
      if (timed.didTimeout()) {
        return { kind: "offline", error: new ApiTimeoutError(timeoutMs) };
      }
      if (init?.signal?.aborted) {
        return { kind: "offline", error: err };
      }
      parsedBody = null;
    }

    if (res.ok) {
      return { kind: "live", status: res.status, data: parsedBody as T };
    }

    const bodyObj =
      parsedBody && typeof parsedBody === "object" ? (parsedBody as Record<string, unknown>) : null;
    const { code, message } = extractApiError(bodyObj, res.status, fallbackPrefix);

    return {
      kind: "http_error",
      status: res.status,
      code,
      message,
      body: bodyObj,
    };
  } finally {
    timed.cleanup();
  }
}

function parseContentDispositionFilename(headerVal: string | null): string | null {
  if (!headerVal) return null;
  const utfMatch = headerVal.match(/filename\*=UTF-8''([^;]+)/i);
  if (utfMatch?.[1]) {
    try {
      return decodeURIComponent(utfMatch[1].trim());
    } catch {
      return utfMatch[1].trim();
    }
  }
  const plainMatch = headerVal.match(/filename="?([^";]+)"?/i);
  return plainMatch?.[1]?.trim() || null;
}

/**
 * Triggers a client-side file download from a Blob, removes the anchor immediately,
 * and defers object URL revocation for 60 s (or earlier on `pagehide`) so slow browsers
 * finish streaming the download before the URL is invalidated.
 */
export function triggerBrowserBlobDownload(blob: Blob, filename: string): void {
  if (typeof window === "undefined" || typeof document === "undefined") {
    return;
  }
  const objectUrl = URL.createObjectURL(blob);
  let revoked = false;
  let timerId: ReturnType<typeof setTimeout> | null = null;

  const revokeOnce = () => {
    if (revoked) return;
    revoked = true;
    if (timerId !== null) {
      clearTimeout(timerId);
      timerId = null;
    }
    window.removeEventListener("pagehide", revokeOnce);
    URL.revokeObjectURL(objectUrl);
  };

  const anchor = document.createElement("a");
  anchor.href = objectUrl;
  anchor.download = filename;
  try {
    document.body.appendChild(anchor);
    anchor.click();
  } finally {
    anchor.remove();
    window.addEventListener("pagehide", revokeOnce, { once: true });
    timerId = setTimeout(revokeOnce, BLOB_REVOKE_DELAY_MS);
  }
}

/**
 * Executes a binary download request against FastAPI with timeout + abort propagation
 * and identical discriminated live / http_error / offline semantics.
 */
export async function apiDownloadBlob(
  url: string,
  init?: RequestInit,
  fallbackPrefix = "Download failed",
  options?: ApiRequestOptions
): Promise<ApiRequestResult<{ blob: Blob; filename: string | null }>> {
  const timeoutMs = options?.timeoutMs ?? UPLOAD_DOWNLOAD_TIMEOUT_MS;
  const timed = createTimedSignal(init?.signal ?? null, timeoutMs);

  try {
    let res: Response;
    try {
      res = await fetch(url, {
        ...init,
        signal: timed.signal,
      });
    } catch (err: unknown) {
      if (timed.didTimeout()) {
        return { kind: "offline", error: new ApiTimeoutError(timeoutMs) };
      }
      return { kind: "offline", error: err };
    }

    if (res.ok) {
      let blob: Blob;
      try {
        blob = await res.blob();
      } catch (err: unknown) {
        if (timed.didTimeout()) {
          return { kind: "offline", error: new ApiTimeoutError(timeoutMs) };
        }
        return { kind: "offline", error: err };
      }
      const filename = parseContentDispositionFilename(
        typeof res.headers?.get === "function" ? res.headers.get("content-disposition") : null
      );
      return { kind: "live", status: res.status, data: { blob, filename } };
    }

    let parsedBody: unknown = null;
    try {
      if (typeof res.json === "function") {
        parsedBody = await res.json();
      }
    } catch {
      parsedBody = null;
    }

    const bodyObj =
      parsedBody && typeof parsedBody === "object" ? (parsedBody as Record<string, unknown>) : null;
    const { code, message } = extractApiError(bodyObj, res.status, fallbackPrefix);

    return {
      kind: "http_error",
      status: res.status,
      code,
      message,
      body: bodyObj,
    };
  } finally {
    timed.cleanup();
  }
}
