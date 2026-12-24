"use client";

import React, { useState } from "react";
import { ChevronDown, ChevronRight, GitBranch, Network, Users, XCircle } from "lucide-react";
import type { OrgChartNode } from "@agentic-hr/contracts";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { LangText } from "@/components/ui/lang-text";
import { OfflineBanner } from "@/components/ui/offline-banner";
import { useAccess } from "@/hooks/use-access";
import { useBackendStatus } from "@/hooks/use-backend-status";
import { useOrgChart } from "@/hooks/use-employees";
import { formatApiErrorMessage } from "@/lib/api-errors";
import { isOfflineError } from "@/lib/api-request";

interface OrgChartViewProps {
  onSelectEmployee: (employeeId: string) => void;
}

interface TreeNodeProps {
  node: OrgChartNode;
  depth: number;
  showEmails: boolean;
  collapsedIds: Set<string>;
  onToggleCollapse: (id: string) => void;
  onSelectEmployee: (id: string) => void;
}

function collectParentIds(nodes: OrgChartNode[], out: Set<string>): void {
  for (const node of nodes) {
    const children = node.children ?? [];
    if (children.length > 0) {
      out.add(node.id);
      collectParentIds(children, out);
    }
  }
}

function OrgTreeNode({
  node,
  depth,
  showEmails,
  collapsedIds,
  onToggleCollapse,
  onSelectEmployee,
}: TreeNodeProps) {
  const children = node.children ?? [];
  const hasChildren = children.length > 0;
  const isCollapsed = collapsedIds.has(node.id);

  return (
    <li className="space-y-2">
      <div
        className={`flex flex-col sm:flex-row sm:items-center justify-between gap-2 rounded-small border border-border bg-card p-3 transition-colors hover:border-primary/50 hover:bg-muted ${
          depth === 0 ? "border-l-4 border-l-primary" : ""
        }`}
      >
        <div className="flex items-center gap-2.5 min-w-0">
          {hasChildren ? (
            <button
              type="button"
              onClick={() => onToggleCollapse(node.id)}
              aria-expanded={!isCollapsed}
              aria-label={
                isCollapsed
                  ? `Expand direct reports for ${node.full_name}`
                  : `Collapse direct reports for ${node.full_name}`
              }
              className="flex h-6 w-6 shrink-0 items-center justify-center rounded border border-border bg-background text-foreground hover:bg-accent/70"
            >
              {isCollapsed ? (
                <ChevronRight className="h-3.5 w-3.5" aria-hidden="true" />
              ) : (
                <ChevronDown className="h-3.5 w-3.5" aria-hidden="true" />
              )}
            </button>
          ) : (
            <span className="inline-block h-6 w-6 shrink-0" aria-hidden="true" />
          )}

          <button
            type="button"
            onClick={() => onSelectEmployee(node.id)}
            className="text-left min-w-0 group"
          >
            <span className="block text-xs font-bold text-foreground group-hover:text-primary truncate">
              <LangText>{node.full_name}</LangText>
            </span>
            <span className="block text-[11px] text-muted-foreground truncate">
              {node.job_title}
              {showEmails ? (
                <>
                  {" "}
                  • <span className="font-mono">{node.email ?? "—"}</span>
                </>
              ) : null}
            </span>
          </button>
        </div>

        <div className="flex flex-wrap items-center gap-1.5 shrink-0">
          {node.department_name && (
            <Badge variant="outline" className="text-[10px]">
              {node.department_name}
            </Badge>
          )}
          <Badge variant={node.status === "active" ? "success" : "warning"} className="text-[10px]">
            {node.status.replace("_", " ")}
          </Badge>
          <Badge variant="primary" className="text-[10px]">
            <Users className="mr-1 h-3 w-3" aria-hidden="true" />
            {node.direct_reports_count}{" "}
            {node.direct_reports_count === 1 ? "direct report" : "direct reports"}
          </Badge>
        </div>
      </div>

      {hasChildren && !isCollapsed && (
        <ul className="ml-6 space-y-2 border-l-2 border-border pl-4">
          {children.map((child) => (
            <OrgTreeNode
              key={child.id}
              node={child}
              depth={depth + 1}
              showEmails={showEmails}
              collapsedIds={collapsedIds}
              onToggleCollapse={onToggleCollapse}
              onSelectEmployee={onSelectEmployee}
            />
          ))}
        </ul>
      )}
    </li>
  );
}

export function OrgChartView({ onSelectEmployee }: OrgChartViewProps) {
  const access = useAccess();
  const { isOffline: isBackendOffline } = useBackendStatus();
  const { data, isLoading, error, refetch, isFetching } = useOrgChart(true);
  const [collapsedIds, setCollapsedIds] = useState<Set<string>>(() => new Set());

  const showEmails = access.canViewFullDirectory;
  const isOffline = isBackendOffline || isOfflineError(error);
  const liveHttpError =
    error && !isOfflineError(error)
      ? formatApiErrorMessage(error, "Failed to load organization chart.")
      : null;

  const handleToggleCollapse = (id: string) => {
    setCollapsedIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) {
        next.delete(id);
      } else {
        next.add(id);
      }
      return next;
    });
  };

  const handleCollapseAll = () => {
    if (!data) return;
    const allParents = new Set<string>();
    collectParentIds(data.roots, allParents);
    setCollapsedIds(allParents);
  };

  const handleExpandAll = () => {
    setCollapsedIds(new Set());
  };

  if (isOffline && !data) {
    return (
      <OfflineBanner
        title="Organization Chart Offline"
        onRetry={() => void refetch()}
        isRetrying={isFetching}
      />
    );
  }

  if (liveHttpError) {
    return (
      <div
        role="alert"
        className="flex items-center justify-between rounded-medium border border-destructive/30 bg-destructive/10 px-4 py-3 text-xs text-destructive"
      >
        <div className="flex items-center gap-2">
          <XCircle className="h-4 w-4 text-destructive shrink-0" aria-hidden="true" />
          <span className="font-medium">{liveHttpError}</span>
        </div>
        <Button type="button" variant="outline" size="sm" onClick={() => void refetch()}>
          Retry
        </Button>
      </div>
    );
  }

  return (
    <div className="space-y-5">
      <Card className="border border-border bg-card shadow-sm">
        <CardHeader>
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="flex items-center gap-2.5">
              <div className="flex h-9 w-9 items-center justify-center rounded-medium bg-primary/10 text-primary">
                <Network className="h-4 w-4" aria-hidden="true" />
              </div>
              <div>
                <CardTitle className="text-base text-foreground">
                  Reporting Hierarchy ({data?.total_employees ?? 0} Employees)
                </CardTitle>
                <CardDescription className="text-xs">
                  Cycle-safe organization tree sourced from public.pub_employees. Click any person
                  to open their profile drawer.
                </CardDescription>
              </div>
            </div>
            <div className="flex items-center gap-2">
              <Button type="button" variant="outline" size="sm" onClick={handleExpandAll}>
                Expand All
              </Button>
              <Button type="button" variant="outline" size="sm" onClick={handleCollapseAll}>
                Collapse All
              </Button>
            </div>
          </div>
        </CardHeader>

        <CardContent>
          {isLoading ? (
            <div className="space-y-3 animate-pulse" aria-busy="true">
              <div className="h-14 rounded-small bg-muted" />
              <div className="ml-6 h-14 rounded-small bg-muted" />
              <div className="ml-12 h-14 rounded-small bg-muted" />
            </div>
          ) : !data || (data.roots.length === 0 && data.unassigned.length === 0) ? (
            <div className="rounded-small border border-dashed border-border bg-background p-6 text-center text-xs text-muted-foreground">
              No organizational hierarchy available yet. Add employees or assign managers in Step 4.
            </div>
          ) : (
            <div className="space-y-6">
              {data.roots.length > 0 && (
                <ul className="space-y-3">
                  {data.roots.map((root) => (
                    <OrgTreeNode
                      key={root.id}
                      node={root}
                      depth={0}
                      showEmails={showEmails}
                      collapsedIds={collapsedIds}
                      onToggleCollapse={handleToggleCollapse}
                      onSelectEmployee={onSelectEmployee}
                    />
                  ))}
                </ul>
              )}

              {data.unassigned.length > 0 && (
                <div className="space-y-3 border-t border-border pt-5">
                  <div className="flex items-center gap-2">
                    <GitBranch className="h-4 w-4 text-warning" aria-hidden="true" />
                    <h3 className="text-sm font-bold text-foreground">
                      Unassigned / No Manager ({data.unassigned.length})
                    </h3>
                  </div>
                  <ul className="space-y-2">
                    {data.unassigned.map((orphan) => (
                      <OrgTreeNode
                        key={orphan.id}
                        node={orphan}
                        depth={0}
                        showEmails={showEmails}
                        collapsedIds={collapsedIds}
                        onToggleCollapse={handleToggleCollapse}
                        onSelectEmployee={onSelectEmployee}
                      />
                    ))}
                  </ul>
                </div>
              )}
            </div>
          )}
        </CardContent>
      </Card>
    </div>
  );
}
