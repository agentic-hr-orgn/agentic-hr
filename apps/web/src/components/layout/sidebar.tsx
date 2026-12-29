"use client";

import React, { useEffect, useRef } from "react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import {
  Users2,
  TerminalSquare,
  BookOpenCheck,
  LayoutDashboard,
  ShieldAlert,
  Settings,
  FolderGit2,
  Building2,
  CalendarCheck2,
  CalendarDays,
  CheckCircle2,
  Rocket,
  MessageSquareText,
  LifeBuoy,
  Sparkles,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Sheet, SheetContent, SheetDescription, SheetTitle } from "@/components/ui/sheet";
import { useAccess } from "@/hooks/use-access";
import { useBackendStatus, type BackendStatusKind } from "@/hooks/use-backend-status";
import { useUIStore } from "@/stores/ui-store";
import { useCurrentUser } from "@/hooks/use-current-user";
import { FEATURES } from "@/lib/features";
import { useReturnFocus } from "@/lib/form-utils";

interface NavItem {
  label: string;
  icon: React.ComponentType<{ className?: string }>;
  href: string;
  badge?: string;
  hrOnly?: boolean;
  recruitmentOnly?: boolean;
}

const navItems: NavItem[] = [
  { label: "Overview", icon: LayoutDashboard, href: "/" },
  { label: "Onboarding Wizard", icon: Rocket, href: "/onboarding", badge: "Setup" },
  { label: "Approvals", icon: CheckCircle2, href: "/approvals", badge: "Human Gate" },
  {
    label: "Candidates",
    icon: Users2,
    href: "/candidates",
    badge: "DocuVerify & Screener",
    recruitmentOnly: true,
  },
  {
    label: "Code Tester",
    icon: TerminalSquare,
    href: "/assessments",
    badge: "E2B Sandbox",
    recruitmentOnly: true,
  },
  { label: "Policy Brain", icon: BookOpenCheck, href: "/policies", badge: "Bilingual RAG" },
  { label: "Policy Chat", icon: MessageSquareText, href: "/chat", badge: "Grounded QA" },
  {
    label: "Policy Gaps",
    icon: Sparkles,
    href: "/policy-gaps",
    badge: "HR Insights",
    hrOnly: true,
  },
  { label: "Helpdesk", icon: LifeBuoy, href: "/helpdesk", badge: "Tickets & SLA" },
  { label: "Leave", icon: CalendarDays, href: "/leave", badge: "AI Intake" },
  { label: "Attendance", icon: CalendarCheck2, href: "/attendance", badge: "Month Lock" },
  { label: "Directory", icon: FolderGit2, href: "/employees", badge: "Sheets View" },
  { label: "Settings", icon: Settings, href: "/settings" },
];

interface SidebarProps {
  isOpen?: boolean;
  onClose?: () => void;
}

interface SidebarContentInnerProps {
  pathname: string;
  visibleNavItems: NavItem[];
  backendStatus: BackendStatusKind;
  useFakeIntegrations: boolean;
  tenantLabel: string;
  userRole: string;
  isHrHead: boolean;
  isPayrollAdmin: boolean;
  hasUser: boolean;
  onNavigate?: () => void;
}

function SidebarContentInner({
  pathname,
  visibleNavItems,
  backendStatus,
  useFakeIntegrations,
  tenantLabel,
  userRole,
  isHrHead,
  isPayrollAdmin,
  hasUser,
  onNavigate,
}: SidebarContentInnerProps) {
  return (
    <>
      <div>
        {/* Brand */}
        <div className="flex items-center justify-between border-b border-sidebar-border/40 px-6 py-5">
          <Link href="/" className="flex items-center gap-3" onClick={onNavigate}>
            <div className="flex h-10 w-10 items-center justify-center rounded-medium bg-primary text-lg font-bold text-primary-foreground shadow-button">
              A
            </div>
            <div>
              <h1 className="text-base font-bold leading-tight tracking-tight text-sidebar-foreground">
                Agentic HR
              </h1>
              <span className="text-xs font-medium text-sidebar-foreground/80">
                Core Platform V1
              </span>
            </div>
          </Link>
        </div>

        {/* Integration Status (ADR 006) — truthful live/offline/checking state */}
        <div className="border-b border-sidebar-border/30 bg-sidebar px-6 py-3">
          <div className="flex items-center justify-between gap-2">
            <span className="text-xs text-sidebar-foreground/85">Integrations:</span>
            {backendStatus === "live" ? (
              <Badge
                variant={useFakeIntegrations ? "warning" : "success"}
                className={
                  useFakeIntegrations
                    ? "border-warning bg-warning text-warning-foreground text-[10px] font-bold uppercase tracking-wider whitespace-nowrap transition-none"
                    : "border-success bg-success text-success-foreground text-[10px] font-bold uppercase tracking-wider whitespace-nowrap transition-none"
                }
              >
                {useFakeIntegrations ? "Fake Mode (ADR 006)" : "Live Mode (ADR 006)"}
              </Badge>
            ) : (
              <Badge
                variant="secondary"
                className="border-sidebar-border bg-sidebar-border text-sidebar-foreground text-[10px] font-bold uppercase tracking-wider whitespace-nowrap"
              >
                {backendStatus === "offline" ? "Offline" : "Checking..."}
              </Badge>
            )}
          </div>
        </div>

        {/* Role-Aware Navigation Links */}
        <nav aria-label="Primary" className="mt-4 space-y-1 px-3">
          {visibleNavItems.map((item) => {
            const Icon = item.icon;
            const isActive =
              item.href === "/"
                ? pathname === "/"
                : pathname === item.href || pathname.startsWith(`${item.href}/`);

            return (
              <Link
                key={item.label}
                href={item.href}
                onClick={onNavigate}
                aria-current={isActive ? "page" : undefined}
                className={`flex items-center justify-between rounded-small px-3 py-2.5 text-sm font-medium transition-all focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring ${
                  isActive
                    ? "bg-primary text-primary-foreground shadow-button"
                    : "text-sidebar-foreground/90 hover:bg-sidebar-border hover:text-sidebar-foreground"
                }`}
              >
                <div className="flex items-center gap-3 min-w-0">
                  <Icon className="h-4 w-4 shrink-0" aria-hidden="true" />
                  <span className="truncate">{item.label}</span>
                </div>
                {item.badge && (
                  <span
                    className={`rounded px-1.5 py-0.5 text-[10px] font-semibold shrink-0 ${
                      isActive
                        ? "bg-primary-hover text-primary-foreground"
                        : "bg-sidebar-border text-sidebar-foreground/85"
                    }`}
                  >
                    {item.badge}
                  </span>
                )}
              </Link>
            );
          })}
        </nav>
      </div>

      {/* Footer Info: Dynamic Tenancy & Role Context */}
      <div className="border-t border-sidebar-border/40 bg-sidebar p-4 text-xs text-sidebar-foreground/80">
        <div className="mb-1 flex items-center justify-between gap-2">
          <div className="flex items-center gap-1.5 overflow-hidden">
            <Building2
              className="h-3.5 w-3.5 text-sidebar-foreground shrink-0"
              aria-hidden="true"
            />
            <span className="font-semibold text-sidebar-foreground/95 truncate">{tenantLabel}</span>
          </div>
          <span className="rounded bg-sidebar-border px-1.5 py-0.5 text-[10px] font-bold text-sidebar-foreground uppercase tracking-wider shrink-0">
            {userRole}
          </span>
        </div>
        <div className="flex items-center gap-1 mt-1 text-[11px] text-sidebar-foreground/80">
          <ShieldAlert className="h-3 w-3 text-sidebar-foreground/85 shrink-0" aria-hidden="true" />
          <span>
            {hasUser ? (isHrHead ? "HR Head" : "Staff") : "Syncing session..."}
            {isPayrollAdmin ? " • Payroll Admin" : ""}
          </span>
        </div>
      </div>
    </>
  );
}

export function Sidebar({ isOpen, onClose }: SidebarProps) {
  const pathname = usePathname();
  const storeIsOpen = useUIStore((state) => state.isSidebarOpen);
  const setSidebarOpen = useUIStore((state) => state.setSidebarOpen);
  const { data: currentUser } = useCurrentUser();
  const access = useAccess();
  const { status: backendStatus, useFakeIntegrations } = useBackendStatus();

  const recruitmentEnabled = FEATURES.recruitment;
  const visibleNavItems = navItems.filter((item) => {
    if (item.recruitmentOnly && !recruitmentEnabled) return false;
    if (item.hrOnly && !access.canViewHrInsights) return false;
    return true;
  });

  const activeIsOpen = isOpen !== undefined ? isOpen : storeIsOpen;
  const handleClose = () => {
    if (onClose) {
      onClose();
    } else {
      setSidebarOpen(false);
    }
  };

  useReturnFocus(activeIsOpen);

  // Close mobile drawer automatically when route pathname changes
  const prevPathnameRef = useRef(pathname);
  useEffect(() => {
    if (prevPathnameRef.current !== pathname) {
      prevPathnameRef.current = pathname;
      if (activeIsOpen) {
        handleClose();
      }
    }
  });

  const userRole = access.status === "ready" && access.role ? access.role.toUpperCase() : "—";
  const tenantLabel = currentUser?.tenant_name || "Workspace";

  const sharedProps: Omit<SidebarContentInnerProps, "onNavigate"> = {
    pathname,
    visibleNavItems,
    backendStatus,
    useFakeIntegrations,
    tenantLabel,
    userRole,
    isHrHead: access.isHrHead,
    isPayrollAdmin: access.isPayrollAdmin,
    hasUser: access.status === "ready",
  };

  return (
    <>
      {/* Desktop Static Sidebar (no dialog semantics) */}
      <aside className="hidden md:fixed md:top-0 md:bottom-0 md:left-0 md:z-30 md:flex md:h-full md:w-64 md:flex-col md:justify-between border-r border-sidebar-border bg-sidebar text-sidebar-foreground overflow-y-auto">
        <SidebarContentInner {...sharedProps} />
      </aside>

      {/* Mobile Navigation Drawer (Radix Sheet) */}
      <Sheet
        open={activeIsOpen}
        onOpenChange={(nextOpen) => {
          if (!nextOpen) {
            handleClose();
          }
        }}
      >
        <SheetContent
          side="left"
          closeLabel="Close sidebar"
          className="w-64 max-w-[85vw] flex flex-col justify-between border-r border-sidebar-border bg-sidebar p-0 text-sidebar-foreground md:hidden"
        >
          <SheetTitle className="sr-only">Navigation menu</SheetTitle>
          <SheetDescription className="sr-only">
            Primary workspace navigation links and tenant status.
          </SheetDescription>
          <SidebarContentInner {...sharedProps} onNavigate={handleClose} />
        </SheetContent>
      </Sheet>
    </>
  );
}
