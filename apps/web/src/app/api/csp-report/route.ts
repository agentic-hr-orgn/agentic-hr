const MAX_CSP_REPORT_BYTES = 16 * 1024;
const ALLOWED_MEDIA_TYPES = new Set([
  "application/csp-report",
  "application/reports+json",
  "application/json",
]);

function sanitizeBlockedOrigin(rawBlockedUri: unknown): string {
  if (typeof rawBlockedUri !== "string") {
    return "unknown";
  }
  const trimmed = rawBlockedUri.trim();
  if (!trimmed) {
    return "unknown";
  }
  const lower = trimmed.toLowerCase();
  if (
    lower === "inline" ||
    lower === "eval" ||
    lower === "self" ||
    lower === "wasm-eval" ||
    lower === "trusted-types-sink"
  ) {
    return lower;
  }
  try {
    const parsed = new URL(trimmed);
    if (parsed.origin && parsed.origin !== "null") {
      return parsed.origin;
    }
    return parsed.protocol || "unknown";
  } catch {
    return "invalid-uri";
  }
}

async function readBoundedBody(req: Request, maxBytes: number): Promise<string | null> {
  if (!req.body) {
    const buffer = await req.arrayBuffer();
    if (buffer.byteLength > maxBytes) {
      return null;
    }
    return new TextDecoder().decode(buffer);
  }

  const reader = req.body.getReader();
  const chunks: Uint8Array[] = [];
  let totalBytes = 0;

  while (true) {
    const { done, value } = await reader.read();
    if (done) {
      break;
    }
    if (value) {
      totalBytes += value.byteLength;
      if (totalBytes > maxBytes) {
        await reader.cancel();
        return null;
      }
      chunks.push(value);
    }
  }

  const combined = new Uint8Array(totalBytes);
  let offset = 0;
  for (const chunk of chunks) {
    combined.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return new TextDecoder().decode(combined);
}

function asStringField(record: Record<string, unknown>, ...keys: string[]): string {
  for (const key of keys) {
    const value = record[key];
    if (typeof value === "string" && value.trim()) {
      return value.trim().slice(0, 128);
    }
  }
  return "unknown";
}

function extractReportEntries(parsed: unknown): Record<string, unknown>[] {
  if (Array.isArray(parsed)) {
    const entries: Record<string, unknown>[] = [];
    for (const item of parsed) {
      if (item && typeof item === "object" && !Array.isArray(item)) {
        const record = item as Record<string, unknown>;
        const body = record.body;
        if (body && typeof body === "object" && !Array.isArray(body)) {
          entries.push(body as Record<string, unknown>);
        } else {
          entries.push(record);
        }
      }
    }
    return entries;
  }

  if (parsed && typeof parsed === "object") {
    const record = parsed as Record<string, unknown>;
    const legacy = record["csp-report"];
    if (legacy && typeof legacy === "object" && !Array.isArray(legacy)) {
      return [legacy as Record<string, unknown>];
    }
    const body = record.body;
    if (body && typeof body === "object" && !Array.isArray(body)) {
      return [body as Record<string, unknown>];
    }
    return [record];
  }

  return [];
}

export async function POST(req: Request): Promise<Response> {
  const rawContentType = req.headers.get("content-type");
  if (rawContentType && rawContentType.trim()) {
    const mediaType = rawContentType.split(";")[0]?.trim().toLowerCase() ?? "";
    if (!ALLOWED_MEDIA_TYPES.has(mediaType)) {
      return new Response(null, { status: 415 });
    }
  }

  const rawContentLength = req.headers.get("content-length");
  if (rawContentLength !== null) {
    const parsedLength = Number(rawContentLength);
    if (!Number.isFinite(parsedLength) || parsedLength < 0) {
      return new Response(null, { status: 400 });
    }
    if (parsedLength > MAX_CSP_REPORT_BYTES) {
      return new Response(null, { status: 413 });
    }
  }

  const rawText = await readBoundedBody(req, MAX_CSP_REPORT_BYTES);
  if (rawText === null) {
    return new Response(null, { status: 413 });
  }

  if (!rawText.trim()) {
    return new Response(null, { status: 400 });
  }

  let parsed: unknown;
  try {
    parsed = JSON.parse(rawText);
  } catch {
    return new Response(null, { status: 400 });
  }

  if (!parsed || typeof parsed !== "object") {
    return new Response(null, { status: 400 });
  }

  const reports = extractReportEntries(parsed);
  for (const report of reports) {
    const sanitized = {
      violatedDirective: asStringField(report, "violated-directive", "violatedDirective"),
      effectiveDirective: asStringField(report, "effective-directive", "effectiveDirective"),
      blockedOrigin: sanitizeBlockedOrigin(report["blocked-uri"] ?? report.blockedURL),
      disposition: asStringField(report, "disposition"),
    };
    console.warn("[csp-report]", JSON.stringify(sanitized));
  }

  return new Response(null, { status: 204 });
}
