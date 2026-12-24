"use client";

import { useCurrentUser } from "@/hooks/use-current-user";
import { useHydrated } from "@/hooks/use-hydrated";

export type AccessStatus = "loading" | "unknown" | "ready";
export type VerifiedRole = "owner" | "manager" | "employee";

export interface AccessState {
  status: AccessStatus;
  role: VerifiedRole | null;
  isOwner: boolean;
  isHrHead: boolean;
  isPayrollAdmin: boolean;
  canManageConnectors: boolean;
  canManageLeaveRules: boolean;
  isHrAdmin: boolean;
  canViewHrInsights: boolean;
  canViewFullDirectory: boolean;
  canEditSensitivePii: boolean;
}

const KNOWN_ROLES: ReadonlySet<string> = new Set<VerifiedRole>(["owner", "manager", "employee"]);

function failClosedAccess(status: "loading" | "unknown"): AccessState {
  return {
    status,
    role: null,
    isOwner: false,
    isHrHead: false,
    isPayrollAdmin: false,
    canManageConnectors: false,
    canManageLeaveRules: false,
    isHrAdmin: false,
    canViewHrInsights: false,
    canViewFullDirectory: false,
    canEditSensitivePii: false,
  };
}

/**
 * Fail-closed client access state derived strictly from verified `/api/v1/auth/me`.
 * Every privileged permission boolean is strictly `false` unless `status === "ready"`
 * and the server-returned role is explicitly recognized.
 */
export function useAccess(): AccessState {
  const hydrated = useHydrated();
  const { data: currentUser, isLoading, isError } = useCurrentUser();

  if (!hydrated || isLoading) {
    return failClosedAccess("loading");
  }

  if (isError || !currentUser) {
    return failClosedAccess("unknown");
  }

  const normalizedRole = typeof currentUser.role === "string" ? currentUser.role.toLowerCase() : "";
  if (!KNOWN_ROLES.has(normalizedRole)) {
    return failClosedAccess("unknown");
  }

  const role = normalizedRole as VerifiedRole;
  const isHrHead = currentUser.is_hr_head === true;
  const isPayrollAdmin = currentUser.is_payroll_admin === true;
  const isOwner = role === "owner";
  const isManager = role === "manager";

  return {
    status: "ready",
    role,
    isOwner,
    isHrHead,
    isPayrollAdmin,
    canManageConnectors: isOwner || isManager || isHrHead,
    canManageLeaveRules: isOwner || isHrHead,
    isHrAdmin: isOwner || isHrHead,
    canViewHrInsights: isOwner || isHrHead,
    canViewFullDirectory: isOwner || isManager || isHrHead || isPayrollAdmin,
    canEditSensitivePii: isOwner || isHrHead || isPayrollAdmin,
  };
}
