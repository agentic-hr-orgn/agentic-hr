import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  ApiTimeoutError,
  BLOB_REVOKE_DELAY_MS,
  apiRequest,
  isAbortError,
  isTimeoutError,
  triggerBrowserBlobDownload,
} from "@/lib/api-request";

describe("P3-23: request timeouts, abort propagation & deferred blob URL revocation", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.restoreAllMocks();
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it("times out a hung apiRequest and returns offline kind with ApiTimeoutError", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation((_url, init) => {
      return new Promise<Response>((_resolve, reject) => {
        init?.signal?.addEventListener("abort", () => {
          const err = new Error("Aborted");
          err.name = "AbortError";
          reject(err);
        });
      });
    });

    const pending = apiRequest<{ ok: boolean }>(
      "http://localhost:8000/api/v1/slow",
      undefined,
      "Slow request failed",
      { timeoutMs: 10_000 }
    );

    await vi.advanceTimersByTimeAsync(10_500);
    const result = await pending;

    expect(result.kind).toBe("offline");
    if (result.kind === "offline") {
      expect(result.error).toBeInstanceOf(ApiTimeoutError);
      expect(isTimeoutError(result.error)).toBe(true);
      expect(isAbortError(result.error)).toBe(false);
      expect((result.error as Error).message).toBe("OFFLINE: request timed out after 10 s");
    }
  });

  it("distinguishes caller abort from timeout so UI can suppress abort toasts", async () => {
    const controller = new AbortController();
    vi.spyOn(globalThis, "fetch").mockImplementation((_url, init) => {
      return new Promise<Response>((_resolve, reject) => {
        init?.signal?.addEventListener("abort", () => {
          const err = new Error("Caller aborted");
          err.name = "AbortError";
          reject(err);
        });
      });
    });

    const pending = apiRequest("http://localhost:8000/api/v1/abortable", {
      signal: controller.signal,
    });

    controller.abort();
    const result = await pending;

    expect(result.kind).toBe("offline");
    if (result.kind === "offline") {
      expect(isAbortError(result.error)).toBe(true);
      expect(isTimeoutError(result.error)).toBe(false);
    }
  });

  it("defers URL.revokeObjectURL by 60 s after download click", async () => {
    const createSpy = vi
      .spyOn(URL, "createObjectURL")
      .mockReturnValue("blob:http://localhost/export-1");
    const revokeSpy = vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});
    const anchor = document.createElement("a");
    vi.spyOn(anchor, "click").mockImplementation(() => {});
    vi.spyOn(document, "createElement").mockReturnValue(anchor);

    triggerBrowserBlobDownload(new Blob(["csv"], { type: "text/csv" }), "export.csv");

    expect(createSpy).toHaveBeenCalledTimes(1);
    expect(revokeSpy).not.toHaveBeenCalled();

    await vi.advanceTimersByTimeAsync(BLOB_REVOKE_DELAY_MS - 1);
    expect(revokeSpy).not.toHaveBeenCalled();

    await vi.advanceTimersByTimeAsync(1);
    expect(revokeSpy).toHaveBeenCalledTimes(1);
    expect(revokeSpy).toHaveBeenCalledWith("blob:http://localhost/export-1");
  });

  it("revokes object URL early on window pagehide and clears the timer", async () => {
    vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:http://localhost/export-2");
    const revokeSpy = vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});
    const anchor = document.createElement("a");
    vi.spyOn(anchor, "click").mockImplementation(() => {});
    vi.spyOn(document, "createElement").mockReturnValue(anchor);

    triggerBrowserBlobDownload(new Blob(["pdf"], { type: "application/pdf" }), "report.pdf");
    expect(revokeSpy).not.toHaveBeenCalled();

    window.dispatchEvent(new Event("pagehide"));
    expect(revokeSpy).toHaveBeenCalledTimes(1);

    await vi.advanceTimersByTimeAsync(BLOB_REVOKE_DELAY_MS);
    expect(revokeSpy).toHaveBeenCalledTimes(1);
  });
});
