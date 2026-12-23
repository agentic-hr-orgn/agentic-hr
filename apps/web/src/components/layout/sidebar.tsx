"use client";

import React, { useEffect } from "react";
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
  X,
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
import { useBackendStatus } from "@/hooks/use-backend-status";
import { useUIStore } from "@/stores/ui-store";
import { useCurrentUser } from "@/hooks/use-current-user";
import { useHydrated } from "@/hooks/use-hydrated";

interface NavItem {
  label: string;
  icon: React.ComponentType<{ className?: string }>;
  href: string;
  badge?: string;
  hrOnly?: boolean;
}

const navItems: NavItem[] = [
  { label: "Overview", icon: LayoutDashboard, href: "/" },
  { label: "Onboarding Wizard", icon: Rocket, href: "/onboarding", badge: "Setup" },
  { label: "Approvals", icon: CheckCircle2, href: "/approvals", badge: "Human Gate" },
  { label: "Candidates", icon: Users2, href: "/candidates", badge: "DocuVerify & Screener" },
  { label: "Code Tester", icon: TerminalSquare, href: "/assessments", badge: "E2B Sandbox" },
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

export function Sidebar({ isOpen, onClose }: SidebarProps) {
  const pathname = usePathname();
  const hydrated = useHydrated();
  const storeIsOpen = useUIStore((state) => state.isSidebarOpen);
  const setSidebarOpen = useUIStore((state) => state.setSidebarOpen);
  const { data: currentUser } = useCurrentUser();
  const { useFakeIntegrations } = useBackendStatus();

  const canViewHrInsights =
    hydrated && (currentUser?.role === "owner" || Boolean(currentUser?.is_hr_head));
  const visibleNavItems = navItems.filter((item) => !item.hrOnly || canViewHrInsights);

  const activeIsOpen = isOpen !== undefined ? isOpen : storeIsOpen;
  const handleClose = () => {
    if (onClose) {
      onClose();
    } else {
      setSidebarOpen(false);
    }
  };

  useEffect(() => {
    if (!activeIsOpen) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        if (onClose) {
          onClose();
        } else {
          setSidebarOpen(false);
        }
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [activeIsOpen, onClose, setSidebarOpen]);

  const userRole = currentUser?.role ? currentUser.role.toUpperCase() : "—";
  const tenantLabel = currentUser?.tenant_name || "Workspace";

  return (
    <aside
      className={`fixed top-0 bottom-0 left-0 z-50 flex h-full w-64 flex-col justify-between border-r border-sidebar-border bg-sidebar text-sidebar-foreground transition-transform duration-200 ease-in-out md:translate-x-0 ${
        activeIsOpen ? "translate-x-0" : "-translate-x-full"
      }`}
    >
      <div>
        {/* Brand & Mobile Close */}
        <div className="flex items-center justify-between border-b border-sidebar-border/40 px-6 py-5">
          <Link href="/" className="flex items-center gap-3" onClick={handleClose}>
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
          <button
            onClick={handleClose}
            className="rounded-small p-1 text-sidebar-foreground/80 hover:bg-sidebar-border hover:text-sidebar-foreground md:hidden"
            aria-label="Close sidebar"
          >
            <X className="h-5 w-5" />
          </button>
        </div>

        {/* Integration Status (ADR 006) */}
        <div className="border-b border-sidebar-border/30 bg-sidebar px-6 py-3">
          <div className="flex items-center justify-between">
            <span className="text-xs text-sidebar-foreground/80">Integrations:</span>
            <Badge
              variant={useFakeIntegrations ? "warning" : "success"}
              className="text-[10px] font-bold uppercase tracking-wider"
            >
              {useFakeIntegrations ? "Fake Mode (ADR 006)" : "Live Mode (ADR 006)"}
            </Badge>
          </div>
        </div>

        {/* Role-Aware Navigation Links */}
        <nav className="mt-4 space-y-1 px-3">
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
                onClick={handleClose}
                className={`flex items-center justify-between rounded-small px-3 py-2.5 text-sm font-medium transition-all ${
                  isActive
                    ? "bg-primary text-primary-foreground shadow-button"
                    : "text-sidebar-foreground/90 hover:bg-sidebar-border hover:text-sidebar-foreground"
                }`}
              >
                <div className="flex items-center gap-3">
                  <Icon className="h-4 w-4" />
                  <span>{item.label}</span>
                </div>
                {item.badge && (
                  <span
                    className={`rounded px-1.5 py-0.5 text-[10px] font-semibold ${
                      isActive
                        ? "bg-primary-foreground/15 text-primary-foreground"
                        : "bg-sidebar-border text-sidebar-foreground/80"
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
      <div className="border-t border-sidebar-border/40 bg-sidebar p-4 text-xs text-sidebar-foreground/75">
        <div className="mb-1 flex items-center justify-between">
          <div className="flex items-center gap-1.5 overflow-hidden">
            <Building2 className="h-3.5 w-3.5 text-primary shrink-0" />
            <span className="font-semibold text-sidebar-foreground/90 truncate">{tenantLabel}</span>
          </div>
          <span className="rounded bg-sidebar-border px-1.5 py-0.5 text-[10px] font-bold text-sidebar-foreground uppercase tracking-wider">
            {userRole}
          </span>
        </div>
        <div className="flex items-center gap-1 mt-1 text-[11px] text-sidebar-foreground/75">
          <ShieldAlert className="h-3 w-3 text-sidebar-foreground/80" />
          <span>
            {currentUser ? (currentUser.is_hr_head ? "HR Head" : "Staff") : "Syncing session..."}
            {currentUser?.is_payroll_admin ? " • Payroll Admin" : ""}
          </span>
        </div>
      </div>
    </aside>
  );
}
