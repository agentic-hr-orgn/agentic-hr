/**
 * Test-only synthetic E2E mock bearer token builder.
 * Loaded strictly via dynamic import when NEXT_PUBLIC_E2E_MOCK_AUTH === "true"
 * so webpack dead-code-eliminates this module from production (.next) bundles.
 */
export function getE2eMockBearer(): string {
  const sub = process.env.NEXT_PUBLIC_E2E_MOCK_SUB?.trim() || "user_test_owner_01";
  const org = process.env.NEXT_PUBLIC_E2E_MOCK_ORG?.trim() || "org_acme_tech_01";
  return `Bearer mock:${sub}:${org}`;
}

export const E2E_MOCK_BEARER: string = getE2eMockBearer();
