import type {
  CompanyProfile,
  Employee,
  HealthResponse,
  PolicyDocument,
} from "@agentic-hr/contracts";
import { ApiHttpError, ApiOfflineError, apiRequest } from "@/lib/api-request";
import { formatBearerToken } from "@/lib/auth-header";
import { API_BASE_URL } from "@/lib/platform";

export type { CompanyProfile, Employee, HealthResponse, PolicyDocument };

export interface TestEmailResult {
  source: "live";
  status: string;
  provider?: string;
  recipient?: string;
  template?: string;
  message_id?: string;
  sent_message_id?: string;
  fake?: boolean;
  timestamp?: string;
  [key: string]: unknown;
}

export async function fetchHealth(signal?: AbortSignal): Promise<HealthResponse> {
  const res = await apiRequest<HealthResponse>(
    `${API_BASE_URL}/api/health`,
    { cache: "no-store", signal },
    "Failed to fetch health",
    { timeoutMs: 10_000 }
  );
  if (res.kind === "live") return res.data;
  if (res.kind === "http_error") {
    throw new ApiHttpError(res.status, res.code, res.message, res.body);
  }
  if (res.error instanceof ApiOfflineError) throw res.error;
  throw new ApiOfflineError("OFFLINE: FastAPI health endpoint is currently unreachable.");
}

export async function fetchCompanyProfile(signal?: AbortSignal): Promise<CompanyProfile> {
  const res = await apiRequest<CompanyProfile>(
    `${API_BASE_URL}/api/synthetic/company`,
    { cache: "no-store", signal },
    "Failed to fetch company profile"
  );
  if (res.kind === "live") return res.data;
  if (res.kind === "http_error") {
    throw new ApiHttpError(res.status, res.code, res.message, res.body);
  }
  if (res.error instanceof ApiOfflineError) throw res.error;
  throw new ApiOfflineError("OFFLINE: FastAPI backend is currently unreachable.");
}

export async function fetchEmployees(signal?: AbortSignal): Promise<Employee[]> {
  const res = await apiRequest<Employee[]>(
    `${API_BASE_URL}/api/synthetic/employees`,
    { cache: "no-store", signal },
    "Failed to fetch employees"
  );
  if (res.kind === "live") return res.data;
  if (res.kind === "http_error") {
    throw new ApiHttpError(res.status, res.code, res.message, res.body);
  }
  if (res.error instanceof ApiOfflineError) throw res.error;
  throw new ApiOfflineError("OFFLINE: FastAPI backend is currently unreachable.");
}

export async function sendTestEmail(
  toEmail: string,
  subject?: string,
  body?: string,
  authToken?: string | null
): Promise<TestEmailResult> {
  const recipient = toEmail.trim();
  if (!recipient) {
    throw new Error("Recipient email address is required to send a test email.");
  }

  const idempotencyKey = `email-test-${Date.now()}-${Math.random().toString(36).substring(2, 9)}`;
  const authHeader = await formatBearerToken(authToken);

  const payload = {
    to_email: recipient,
    subject: subject || "Platform Connector Verification: Test Email",
    body_text:
      body || "System test email dispatched via Agentic HR least-privilege Gmail connector.",
    template_name: "system_test_email",
    template_variables: {
      recipient_name: recipient,
      integration_name: "Google Workspace Gmail (ADR 006)",
      test_timestamp: new Date().toISOString(),
    },
    force_retry: true,
  };

  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    "Idempotency-Key": idempotencyKey,
  };
  if (authHeader) {
    headers.Authorization = authHeader;
  }

  const res = await apiRequest<Record<string, unknown>>(
    `${API_BASE_URL}/api/v1/connectors/email/send`,
    {
      method: "POST",
      headers,
      body: JSON.stringify(payload),
    },
    "Email connector request failed"
  );

  if (res.kind === "live") {
    return {
      source: "live",
      status: String(res.data?.status ?? "success"),
      ...res.data,
    };
  }

  if (res.kind === "http_error") {
    throw new ApiHttpError(res.status, res.code, res.message, res.body);
  }

  if (res.error instanceof ApiOfflineError) {
    throw res.error;
  }
  throw new ApiOfflineError("OFFLINE: FastAPI backend is unreachable; test email was not sent.");
}
