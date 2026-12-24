import { describe, it, expect, vi, beforeEach } from "vitest";
import { ApiHttpError, ApiOfflineError } from "@/lib/api-request";
import { sendTestEmail } from "@/lib/api-client";

describe("Dashboard 'Send Test Email' Integration (Truthful Offline Behavior)", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it("calls POST /api/v1/connectors/email/send with Idempotency-Key and no hardcoded X-Tenant-ID", async () => {
    const mockBackendResponse = {
      status: "success",
      message_id: "fake_msg_live_12345",
      sent_message_id: "550e8400-e29b-41d4-a716-446655440000",
      recipient: "owner@acme-tech.example",
      fake: true,
    };

    const fetchSpy = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce({
      ok: true,
      status: 200,
      json: async () => mockBackendResponse,
    } as Response);

    const res = await sendTestEmail(
      "owner@acme-tech.example",
      "Test Subject",
      "Test Body",
      "test_token_abc"
    );

    expect(fetchSpy).toHaveBeenCalledTimes(1);
    const [url, options] = fetchSpy.mock.calls[0];
    expect(url).toContain("/api/v1/connectors/email/send");
    expect(options?.method).toBe("POST");

    const headers = options?.headers as Record<string, string>;
    expect(headers["Content-Type"]).toBe("application/json");
    expect(headers["Authorization"]).toBe("Bearer test_token_abc");
    expect(headers["Idempotency-Key"]).toMatch(/^email-test-\d+-[a-z0-9]+$/);
    expect(headers["X-Tenant-ID"]).toBeUndefined();

    const body = JSON.parse(options?.body as string);
    expect(body.to_email).toBe("owner@acme-tech.example");
    expect(body.template_name).toBe("system_test_email");
    expect(body.force_retry).toBe(true);
    expect(body.template_variables.integration_name).toBe("Google Workspace Gmail (ADR 006)");

    expect(res).toEqual({
      source: "live",
      ...mockBackendResponse,
    });
  });

  it("rejects with ApiOfflineError when backend is offline instead of simulating success", async () => {
    vi.spyOn(globalThis, "fetch").mockRejectedValueOnce(new TypeError("Failed to fetch"));

    await expect(sendTestEmail("owner@acme-tech.example")).rejects.toBeInstanceOf(ApiOfflineError);
  });

  it("rejects blank recipient email addresses", async () => {
    await expect(sendTestEmail("   ")).rejects.toThrow(/Recipient email address is required/i);
  });

  it("throws ApiHttpError instead of fabricating success when backend returns HTTP 403 / 503", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValueOnce({
      ok: false,
      status: 403,
      statusText: "Forbidden",
      json: async () => ({
        error: {
          code: "FORBIDDEN",
          message: "CONNECTOR_READ_ONLY: Connector is configured in read-only mode.",
        },
      }),
    } as Response);

    await expect(sendTestEmail("owner@acme-tech.example")).rejects.toMatchObject({
      name: "ApiHttpError",
      status: 403,
      code: "FORBIDDEN",
      message: "CONNECTOR_READ_ONLY: Connector is configured in read-only mode.",
    });

    vi.spyOn(globalThis, "fetch").mockResolvedValueOnce({
      ok: false,
      status: 503,
      statusText: "Service Unavailable",
      json: async () => ({
        error: {
          code: "SERVICE_UNAVAILABLE",
          message: "CONNECTOR_UNAVAILABLE: Upstream unavailable",
        },
      }),
    } as Response);

    await expect(sendTestEmail("owner@acme-tech.example")).rejects.toBeInstanceOf(ApiHttpError);
  });
});
