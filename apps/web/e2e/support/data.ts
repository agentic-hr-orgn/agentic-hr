import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";

export const E2E_WEB_PORT = (process.env.E2E_WEB_PORT || "3000").trim();
export const E2E_API_PORT = (process.env.E2E_API_PORT || "8000").trim();
export const E2E_WEB_URL = `http://127.0.0.1:${E2E_WEB_PORT}`;
export const E2E_API_URL = `http://127.0.0.1:${E2E_API_PORT}`;

export interface PersonaSpec {
  readonly key: string;
  readonly sub: string;
  readonly org: string;
  readonly label: string;
  readonly expectedRole: "owner" | "manager" | "employee" | "outsider";
  readonly isHrHead: boolean;
}

export const PERSONAS = {
  owner: {
    key: "owner",
    sub: "user_test_owner_01",
    org: "org_acme_tech_01",
    label: "Acme Owner (EMP-001)",
    expectedRole: "owner",
    isHrHead: true,
  },
  hrHead: {
    key: "hrHead",
    sub: "user_test_recruiter_02",
    org: "org_acme_tech_01",
    label: "Acme HR Head (EMP-002)",
    expectedRole: "manager",
    isHrHead: true,
  },
  manager: {
    key: "manager",
    sub: "user_test_hm_03",
    org: "org_acme_tech_01",
    label: "Acme Engineering VP (EMP-003)",
    expectedRole: "manager",
    isHrHead: false,
  },
  employee: {
    key: "employee",
    sub: "user_test_employee_04",
    org: "org_acme_tech_01",
    label: "Acme Staff Employee (EMP-006)",
    expectedRole: "employee",
    isHrHead: false,
  },
  globexOwner: {
    key: "globexOwner",
    sub: "user_test_globex_owner_07",
    org: "org_globex_corp_02",
    label: "Globex Owner (Second Tenant)",
    expectedRole: "owner",
    isHrHead: true,
  },
  outsider: {
    key: "outsider",
    sub: "user_test_outsider_99",
    org: "org_acme_tech_01",
    label: "Zero-Membership Outsider",
    expectedRole: "outsider",
    isHrHead: false,
  },
} as const satisfies Record<string, PersonaSpec>;

export type PersonaKey = keyof typeof PERSONAS;

export function uniqueSuffix(prefix = "e2e"): string {
  const token = crypto.randomBytes(3).toString("hex");
  const stamp = Date.now().toString(36).slice(-5);
  return `${prefix}-${stamp}-${token}`;
}

export function fixturePath(fileName: string): string {
  return path.resolve(__dirname, "../fixtures", fileName);
}

export function sha256Hex(buffer: Buffer): string {
  return crypto.createHash("sha256").update(buffer).digest("hex");
}

export function readFileSha256(filePath: string): string {
  return sha256Hex(fs.readFileSync(filePath));
}

export function readLiveStateMetadata(): {
  run_id: string;
  db_name: string;
  storage_root: string;
  seeded_policy_id?: string;
  seeded_policy_title?: string;
} | null {
  const stateFile = path.resolve(
    process.env.E2E_STATE_FILE || path.resolve(__dirname, "../../test-results/.e2e-live-state.json")
  );
  if (!fs.existsSync(stateFile)) {
    return null;
  }
  return JSON.parse(fs.readFileSync(stateFile, "utf8")) as {
    run_id: string;
    db_name: string;
    storage_root: string;
    seeded_policy_id?: string;
    seeded_policy_title?: string;
  };
}

export function mockAuthHeader(persona: PersonaKey): string {
  const spec = PERSONAS[persona];
  return `Bearer mock:${spec.sub}:${spec.org}`;
}

export async function apiFetchAs(
  persona: PersonaKey,
  apiPath: string,
  init?: RequestInit
): Promise<Response> {
  const headers = new Headers(init?.headers);
  headers.set("Authorization", mockAuthHeader(persona));
  if (init?.body && !(init.body instanceof FormData) && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }
  const url = apiPath.startsWith("http") ? apiPath : `${E2E_API_URL}${apiPath}`;
  return fetch(url, { ...init, headers });
}
