"use client";

import React, { useId, useState } from "react";
import Link from "next/link";
import {
  ArrowLeft,
  ChevronLeft,
  ChevronRight,
  Database,
  FileSpreadsheet,
  Network,
  RefreshCw,
  Search,
  ShieldAlert,
  UserPlus,
  Users,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Field, FieldControl, FieldLabel } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { Select } from "@/components/ui/select";
import { LangText } from "@/components/ui/lang-text";
import { OfflineBanner } from "@/components/ui/offline-banner";
import { AddEmployeeModal } from "@/components/employees/add-employee-modal";
import { EmployeeProfileDrawer } from "@/components/employees/employee-profile-drawer";
import { OrgChartView } from "@/components/employees/org-chart-view";
import { useAccess } from "@/hooks/use-access";
import { useBackendStatus } from "@/hooks/use-backend-status";
import { useDepartments } from "@/hooks/use-departments";
import { useEmployees } from "@/hooks/use-employees";
import { useFormatters } from "@/hooks/use-formatters";
import { useHydrated } from "@/hooks/use-hydrated";
import { formatApiErrorMessage } from "@/lib/api-errors";
import { isOfflineError } from "@/lib/api-request";

const PAGE_SIZE = 15;

export default function EmployeesPage() {
  const searchInputId = useId();
  const deptSelectId = useId();
  const statusSelectId = useId();
  const typeSelectId = useId();
  const tableCaptionId = useId();

  const hydrated = useHydrated();
  const access = useAccess();
  const { formatTime } = useFormatters();
  const {
    isOffline: isBackendOffline,
    useFakeIntegrations,
    refetch: refetchHealth,
  } = useBackendStatus();
  const { data: departments = [] } = useDepartments();

  const [viewMode, setViewMode] = useState<"directory" | "org-chart">("directory");
  const [search, setSearch] = useState("");
  const [departmentId, setDepartmentId] = useState("");
  const [statusFilter, setStatusFilter] = useState("");
  const [employmentType, setEmploymentType] = useState("");
  const [page, setPage] = useState(1);

  const [selectedEmployeeId, setSelectedEmployeeId] = useState<string | null>(null);
  const [isAddModalOpen, setIsAddModalOpen] = useState(false);
  const [manualReloadedAt, setManualReloadedAt] = useState<string | null>(null);

  const { data, isLoading, isFetching, error, refetch, dataUpdatedAt } = useEmployees({
    search,
    departmentId,
    status: statusFilter,
    employmentType,
    page,
    pageSize: PAGE_SIZE,
  });

  const effectiveDepartments = hydrated ? departments : [];
  const effectiveIsLoading = hydrated ? isLoading : false;
  const effectiveIsFetching = hydrated ? isFetching : false;

  const lastReloadedAt =
    manualReloadedAt || (hydrated && dataUpdatedAt ? formatTime(new Date(dataUpdatedAt)) : null);

  const employees = hydrated ? (data?.items ?? []) : [];
  const total = hydrated ? (data?.total ?? 0) : 0;
  const totalPages = Math.max(1, hydrated ? (data?.total_pages ?? 1) : 1);

  const isOffline = hydrated && (isBackendOffline || isOfflineError(error));
  const liveHttpError =
    hydrated && error && !isOfflineError(error)
      ? formatApiErrorMessage(error, "Failed to load employee directory.")
      : null;

  const canCreateEmployee = hydrated && access.isHrAdmin;
  const canViewFullDirectory = hydrated && access.canViewFullDirectory;
  const canEditSensitive = hydrated && access.canEditSensitivePii;

  const handleReload = async () => {
    refetchHealth();
    await refetch();
    setManualReloadedAt(formatTime(new Date()));
  };

  return (
    <div className="space-y-6 bg-background pb-10">
      {/* Top Header */}
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4 border-b border-border pb-5">
        <div>
          <div className="flex items-center gap-2 mb-1">
            <Link
              href="/"
              className="text-xs text-muted-foreground hover:text-primary flex items-center gap-1 font-medium transition-colors"
            >
              <ArrowLeft className="h-3.5 w-3.5" aria-hidden="true" />
              Dashboard
            </Link>
            <span className="text-muted-foreground text-xs">/</span>
            <span className="text-xs text-foreground font-semibold">Directory</span>
          </div>
          <h1 className="text-2xl font-bold tracking-tight text-foreground">
            Employee Directory &amp; Sheets Synchronization
          </h1>
          <p className="text-xs md:text-sm text-muted-foreground">
            PostgreSQL 16 is authoritative (<code className="font-mono">pub_employees</code>);
            Google Sheets serves as a synced view (ADR 002 &amp; ADR 005).
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <Badge variant="primary">Postgres Authoritative</Badge>
          <Badge variant={isOffline ? "warning" : "success"}>
            {isOffline ? "Offline" : "Live Feed"}
          </Badge>
        </div>
      </div>

      {/* OfflineBanner ONLY when genuinely offline */}
      {isOffline && (
        <OfflineBanner
          title="Directory Offline"
          onRetry={() => void handleReload()}
          isRetrying={effectiveIsFetching}
        />
      )}

      {/* Explicit Live HTTP Error Alert (never masked as Standby) */}
      {liveHttpError && !isOffline && (
        <div
          role="alert"
          className="flex flex-col sm:flex-row sm:items-center justify-between gap-3 rounded-medium border border-destructive/30 bg-destructive/10 px-4 py-3 text-xs text-destructive shadow-sm"
        >
          <div className="flex items-center gap-2">
            <ShieldAlert className="h-4 w-4 text-destructive shrink-0" aria-hidden="true" />
            <span className="font-medium">{liveHttpError}</span>
          </div>
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={() => void handleReload()}
            disabled={effectiveIsFetching}
            className="border-destructive/30 bg-card text-destructive hover:bg-destructive/15 h-7 px-3 text-xs"
          >
            Retry
          </Button>
        </div>
      )}

      {/* View Switcher & Global Actions Bar */}
      <div className="flex flex-col lg:flex-row lg:items-center justify-between gap-3">
        <div
          role="tablist"
          aria-label="Employee view mode"
          className="inline-flex rounded-small border border-border bg-card p-1 shadow-sm"
        >
          <button
            type="button"
            role="tab"
            aria-selected={viewMode === "directory"}
            onClick={() => setViewMode("directory")}
            className={`inline-flex items-center gap-1.5 rounded-small px-3.5 py-1.5 text-xs font-bold transition-colors ${
              viewMode === "directory"
                ? "bg-primary text-primary-foreground"
                : "text-muted-foreground hover:text-foreground"
            }`}
          >
            <Users className="h-3.5 w-3.5" aria-hidden="true" />
            Directory Table
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={viewMode === "org-chart"}
            onClick={() => setViewMode("org-chart")}
            className={`inline-flex items-center gap-1.5 rounded-small px-3.5 py-1.5 text-xs font-bold transition-colors ${
              viewMode === "org-chart"
                ? "bg-primary text-primary-foreground"
                : "text-muted-foreground hover:text-foreground"
            }`}
          >
            <Network className="h-3.5 w-3.5" aria-hidden="true" />
            Org Chart
          </button>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          {lastReloadedAt && (
            <p
              data-testid="last-reloaded-pkt"
              className="text-[11px] font-mono text-muted-foreground mr-1"
            >
              Last reloaded: {lastReloadedAt}
            </p>
          )}
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={() => void handleReload()}
            disabled={effectiveIsFetching}
            className="bg-card text-xs inline-flex items-center gap-1.5"
          >
            <RefreshCw
              className={`h-3.5 w-3.5 ${effectiveIsFetching ? "animate-spin" : ""}`}
              aria-hidden="true"
            />
            {effectiveIsFetching ? "Reloading..." : "Reload Postgres Data"}
          </Button>

          <Link
            href="/onboarding"
            className="inline-flex items-center gap-1.5 rounded-small border border-border bg-card px-3 py-1.5 text-xs font-semibold text-foreground hover:bg-muted"
          >
            <FileSpreadsheet className="h-3.5 w-3.5 text-primary" aria-hidden="true" />
            Bulk Import (.xlsx)
          </Link>

          {canCreateEmployee && (
            <Button
              type="button"
              size="sm"
              onClick={() => setIsAddModalOpen(true)}
              className="bg-primary text-primary-foreground hover:bg-primary-hover inline-flex items-center gap-1.5 text-xs"
            >
              <UserPlus className="h-3.5 w-3.5" aria-hidden="true" />
              Add Employee
            </Button>
          )}
        </div>
      </div>

      {viewMode === "directory" ? (
        <Card className="border border-border bg-card shadow-sm">
          <CardHeader className="space-y-4">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <Database className="h-4 w-4 text-primary" aria-hidden="true" />
                <CardTitle className="text-base text-foreground">
                  Employees ({effectiveIsLoading ? "..." : total})
                </CardTitle>
              </div>
              <span className="text-[11px] text-muted-foreground">
                {useFakeIntegrations ? "Fake Integration Mode" : "Live Workspace Mode"} • Click any
                row to view profile &amp; document vault
              </span>
            </div>
            <CardDescription className="sr-only">
              Searchable and paginated employee directory queried from public.pub_employees
            </CardDescription>

            {/* Filters Bar (resets page to 1 on any filter update) */}
            <div role="search" aria-label="Filter employee directory">
              <fieldset>
                <legend className="sr-only">Filter employee directory</legend>
                <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
                  <Field controlId={searchInputId} className="gap-1">
                    <FieldLabel className="text-[11px] font-semibold text-muted-foreground">
                      Search Directory
                    </FieldLabel>
                    <div className="relative">
                      <Search
                        className="pointer-events-none absolute left-2.5 top-2.5 h-3.5 w-3.5 text-muted-foreground z-10"
                        aria-hidden="true"
                      />
                      <FieldControl>
                        <Input
                          type="search"
                          value={search}
                          onChange={(e) => {
                            setSearch(e.target.value);
                            setPage(1);
                          }}
                          placeholder="Name, email, title, code..."
                          className="h-8 bg-card py-1.5 pl-8 pr-3 text-xs text-foreground"
                        />
                      </FieldControl>
                    </div>
                  </Field>

                  <Field controlId={deptSelectId} className="gap-1">
                    <FieldLabel className="text-[11px] font-semibold text-muted-foreground">
                      Department
                    </FieldLabel>
                    <FieldControl>
                      <Select
                        value={departmentId}
                        onChange={(e) => {
                          setDepartmentId(e.target.value);
                          setPage(1);
                        }}
                        className="h-8 bg-card px-2.5 py-1.5 text-xs text-foreground"
                      >
                        <option value="">All Departments</option>
                        {effectiveDepartments.map((dept) => (
                          <option key={dept.id} value={dept.id}>
                            {dept.name}
                          </option>
                        ))}
                      </Select>
                    </FieldControl>
                  </Field>

                  <Field controlId={statusSelectId} className="gap-1">
                    <FieldLabel className="text-[11px] font-semibold text-muted-foreground">
                      Status
                    </FieldLabel>
                    <FieldControl>
                      <Select
                        value={statusFilter}
                        onChange={(e) => {
                          setStatusFilter(e.target.value);
                          setPage(1);
                        }}
                        className="h-8 bg-card px-2.5 py-1.5 text-xs text-foreground"
                      >
                        <option value="">All Statuses</option>
                        <option value="active">Active</option>
                        <option value="invited">Invited</option>
                        <option value="on_leave">On Leave</option>
                        <option value="terminated">Terminated</option>
                        <option value="resigned">Resigned</option>
                      </Select>
                    </FieldControl>
                  </Field>

                  <Field controlId={typeSelectId} className="gap-1">
                    <FieldLabel className="text-[11px] font-semibold text-muted-foreground">
                      Employment Type
                    </FieldLabel>
                    <FieldControl>
                      <Select
                        value={employmentType}
                        onChange={(e) => {
                          setEmploymentType(e.target.value);
                          setPage(1);
                        }}
                        className="h-8 bg-card px-2.5 py-1.5 text-xs text-foreground"
                      >
                        <option value="">All Types</option>
                        <option value="full_time">Full Time</option>
                        <option value="part_time">Part Time</option>
                        <option value="contract">Contract</option>
                        <option value="intern">Intern</option>
                      </Select>
                    </FieldControl>
                  </Field>
                </div>
              </fieldset>
            </div>
          </CardHeader>

          <CardContent className="space-y-4">
            {effectiveIsLoading ? (
              <div className="space-y-2.5 animate-pulse" aria-busy="true">
                {Array.from({ length: 5 }).map((_, i) => (
                  <div key={i} className="h-10 rounded-small bg-muted" />
                ))}
              </div>
            ) : employees.length > 0 ? (
              <>
                <div
                  tabIndex={0}
                  role="region"
                  aria-labelledby={tableCaptionId}
                  className="overflow-x-auto rounded-small border border-border"
                >
                  <table className="w-full border-collapse text-left text-xs">
                    <caption id={tableCaptionId} className="sr-only">
                      Non-sensitive employee directory table sourced from public.pub_employees
                    </caption>
                    <thead className="bg-sidebar text-sidebar-foreground">
                      <tr>
                        <th scope="col" className="px-3 py-2.5 font-semibold">
                          Name
                        </th>
                        <th scope="col" className="px-3 py-2.5 font-semibold">
                          Email
                        </th>
                        <th scope="col" className="px-3 py-2.5 font-semibold">
                          Department
                        </th>
                        <th scope="col" className="px-3 py-2.5 font-semibold">
                          Job Title
                        </th>
                        <th scope="col" className="px-3 py-2.5 font-semibold">
                          Type
                        </th>
                        <th scope="col" className="px-3 py-2.5 font-semibold">
                          Status
                        </th>
                        <th scope="col" className="px-3 py-2.5 font-semibold">
                          Join Date
                        </th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-border bg-card">
                      {employees.map((emp) => (
                        <tr
                          key={emp.id}
                          onClick={() => setSelectedEmployeeId(emp.id)}
                          className="cursor-pointer transition-colors hover:bg-muted"
                        >
                          <th scope="row" className="px-3 py-2.5 font-bold text-foreground">
                            <button
                              type="button"
                              onClick={(e) => {
                                e.stopPropagation();
                                setSelectedEmployeeId(emp.id);
                              }}
                              className="text-left hover:text-primary hover:underline"
                            >
                              <LangText>{emp.full_name}</LangText>
                            </button>
                          </th>
                          <td className="px-3 py-2.5 font-mono text-[11px] text-muted-foreground">
                            {emp.email ??
                              (!canViewFullDirectory ? (
                                <span
                                  aria-label="Work email restricted by role"
                                  className="font-sans italic text-muted-foreground"
                                >
                                  Restricted
                                </span>
                              ) : (
                                "—"
                              ))}
                          </td>
                          <td className="px-3 py-2.5 text-muted-foreground">
                            {emp.department_name || "Unassigned"}
                          </td>
                          <td className="px-3 py-2.5 text-foreground">{emp.job_title}</td>
                          <td className="px-3 py-2.5 capitalize text-muted-foreground">
                            {emp.employment_type.replace("_", " ")}
                          </td>
                          <td className="px-3 py-2.5">
                            <Badge
                              variant={emp.status === "active" ? "success" : "warning"}
                              className="text-[10px]"
                            >
                              {emp.status.replace("_", " ")}
                            </Badge>
                          </td>
                          <td className="px-3 py-2.5 font-mono text-[11px] text-muted-foreground">
                            {emp.join_date ??
                              (!canViewFullDirectory ? (
                                <span
                                  aria-label="Join date restricted by role"
                                  className="font-sans italic text-muted-foreground"
                                >
                                  Restricted
                                </span>
                              ) : (
                                "—"
                              ))}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>

                {/* Server-Side Pagination Controls */}
                <div className="flex flex-wrap items-center justify-between gap-2 pt-1 text-xs text-muted-foreground">
                  <span>
                    Page <strong>{page}</strong> of <strong>{totalPages}</strong> •{" "}
                    <strong>{total}</strong> total employees
                  </span>
                  <div className="flex items-center gap-2">
                    <Button
                      type="button"
                      variant="outline"
                      size="sm"
                      disabled={page <= 1}
                      onClick={() => setPage((p) => Math.max(1, p - 1))}
                      className="h-7 px-2.5 text-xs inline-flex items-center gap-1"
                    >
                      <ChevronLeft className="h-3.5 w-3.5" aria-hidden="true" />
                      Previous
                    </Button>
                    <Button
                      type="button"
                      variant="outline"
                      size="sm"
                      disabled={page >= totalPages}
                      onClick={() => setPage((p) => p + 1)}
                      className="h-7 px-2.5 text-xs inline-flex items-center gap-1"
                    >
                      Next
                      <ChevronRight className="h-3.5 w-3.5" aria-hidden="true" />
                    </Button>
                  </div>
                </div>
              </>
            ) : (
              <div className="rounded-small border border-dashed border-border bg-background p-8 text-center text-xs text-muted-foreground">
                <p className="font-semibold text-foreground">
                  No employees found matching your filters.
                </p>
                <p className="mt-1">
                  Try clearing filters, adding an employee manually, or running Excel Bulk Import.
                </p>
              </div>
            )}
          </CardContent>
        </Card>
      ) : (
        <OrgChartView onSelectEmployee={(id) => setSelectedEmployeeId(id)} />
      )}

      {/* Add Employee Modal */}
      {isAddModalOpen && canCreateEmployee && (
        <AddEmployeeModal
          onClose={() => setIsAddModalOpen(false)}
          departments={effectiveDepartments}
          managerOptions={employees}
          canEditSensitive={canEditSensitive}
        />
      )}

      {/* Employee Profile & Encrypted PII / Document Vault Drawer */}
      <EmployeeProfileDrawer
        employeeId={selectedEmployeeId}
        onClose={() => setSelectedEmployeeId(null)}
        departments={effectiveDepartments}
        managerOptions={employees}
      />
    </div>
  );
}
