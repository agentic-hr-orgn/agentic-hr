/**
 * Shared RFC 2606 `.example` synthetic test identities matching `apps/api/app/core/dev_identities.py`
 * (P3-07 closure). Never use personal email addresses or real domains in tests.
 */
export const TEST_IDENTITIES = {
  ownerEmail: "owner@acme-tech.example",
  recruiterEmail: "recruiter@acme-tech.example",
  hmEmail: "hm@acme-tech.example",
  employeeEmail: "employee@acme-tech.example",
  candidate1Email: "candidate1@globex-corp.example",
  candidate2Email: "candidate2@acme-tech.example",
  globexOwnerEmail: "owner@globex-corp.example",
  aminaEmail: "amina@acme-tech.example",
  zainabEmail: "zainab@acme-tech.example",
  orphanEmail: "orphan@acme-tech.example",
} as const;
