"use client";

import React, { useState } from "react";
import { Save, Settings2, XCircle } from "lucide-react";
import type { AssigneeRole, TicketAssignmentRule } from "@agentic-hr/contracts";
import {
  ASSIGNEE_ROLES,
  ASSIGNEE_ROLE_LABELS,
  CATEGORY_LABELS,
  type StaffAssigneeOption,
} from "@/components/helpdesk/ticket-status-badges";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Field, FieldControl, FieldLabel } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { Select } from "@/components/ui/select";
import { useUpdateTicketRule } from "@/hooks/use-tickets";
import { isOfflineError } from "@/lib/api-request";
import { parseDecimal } from "@/lib/form-utils";
import { useToastStore } from "@/stores/toast-store";

interface AssignmentRuleRowProps {
  rule: TicketAssignmentRule;
  staffOptions: StaffAssigneeOption[];
  isOffline: boolean;
}

function AssignmentRuleRow({ rule, staffOptions, isOffline }: AssignmentRuleRowProps) {
  const updateRule = useUpdateTicketRule();
  const pushToast = useToastStore((s) => s.pushToast);

  const [role, setRole] = useState<AssigneeRole>(rule.default_assignee_role);
  const [assigneeUserId, setAssigneeUserId] = useState<string>(rule.default_assignee_user_id ?? "");
  const [slaHours, setSlaHours] = useState<string>(String(rule.sla_hours));
  const [reminderBeforeHours, setReminderBeforeHours] = useState<string>(
    String(rule.reminder_before_hours)
  );
  const [reopenDays, setReopenDays] = useState<string>(String(rule.reopen_window_days));
  const [rowError, setRowError] = useState<string | null>(null);

  const categoryLabel = CATEGORY_LABELS[rule.category] ?? rule.category;

  const handleSave = async () => {
    if (updateRule.isPending || isOffline) return;
    setRowError(null);

    const parsedSla = parseDecimal(slaHours, {
      min: 1,
      max: 720,
      decimals: 0,
      label: `${categoryLabel} SLA hours`,
    });
    if (!parsedSla.ok) {
      setRowError(parsedSla.message);
      return;
    }
    const parsedReminder = parseDecimal(reminderBeforeHours, {
      min: 0,
      max: 719,
      decimals: 0,
      label: `${categoryLabel} reminder hours`,
    });
    if (!parsedReminder.ok) {
      setRowError(parsedReminder.message);
      return;
    }
    if (parsedReminder.value >= parsedSla.value) {
      setRowError(`${categoryLabel}: Reminder hours must be strictly less than SLA hours.`);
      return;
    }
    const parsedReopen = parseDecimal(reopenDays, {
      min: 0,
      max: 90,
      decimals: 0,
      label: `${categoryLabel} reopen window`,
    });
    if (!parsedReopen.ok) {
      setRowError(parsedReopen.message);
      return;
    }

    try {
      await updateRule.mutateAsync({
        category: rule.category,
        payload: {
          default_assignee_role: role,
          default_assignee_user_id: assigneeUserId ? assigneeUserId : null,
          sla_hours: parsedSla.value,
          reminder_before_hours: parsedReminder.value,
          reopen_window_days: parsedReopen.value,
        },
      });
      pushToast({
        variant: "success",
        title: `Saved ${categoryLabel} Rule`,
        description: `SLA ${parsedSla.value}h, Reminder -${parsedReminder.value}h, Reopen ${parsedReopen.value}d.`,
      });
    } catch (err: unknown) {
      if (!isOfflineError(err)) {
        setRowError(err instanceof Error ? err.message : "Failed to save assignment rule.");
      }
    }
  };

  return (
    <tr className="border-b border-border/70 last:border-b-0">
      <td className="py-3 pr-3 align-top">
        <p className="text-xs font-bold text-foreground">{categoryLabel}</p>
        <p className="font-mono text-[10px] text-muted-foreground">{rule.category}</p>
        {rowError && (
          <p role="alert" className="mt-1 flex items-center gap-1 text-[11px] text-destructive">
            <XCircle className="h-3 w-3 shrink-0" aria-hidden="true" />
            <span>{rowError}</span>
          </p>
        )}
      </td>

      <td className="py-3 pr-2 align-top">
        <Field controlId={`rule-role-${rule.category}`} className="gap-0">
          <FieldLabel className="sr-only">{`${categoryLabel} default assignee role`}</FieldLabel>
          <FieldControl>
            <Select
              value={role}
              onChange={(e) => setRole(e.target.value as AssigneeRole)}
              disabled={isOffline}
              className="h-8 bg-card px-2 py-1.5 text-xs text-foreground"
            >
              {ASSIGNEE_ROLES.map((r) => (
                <option key={r} value={r}>
                  {ASSIGNEE_ROLE_LABELS[r]}
                </option>
              ))}
            </Select>
          </FieldControl>
        </Field>
      </td>

      <td className="py-3 pr-2 align-top">
        <Field controlId={`rule-user-${rule.category}`} className="gap-0">
          <FieldLabel className="sr-only">{`${categoryLabel} default assignee user`}</FieldLabel>
          <FieldControl>
            <Select
              value={assigneeUserId}
              onChange={(e) => setAssigneeUserId(e.target.value)}
              disabled={isOffline}
              className="h-8 bg-card px-2 py-1.5 text-xs text-foreground"
            >
              <option value="">Fallback to Role</option>
              {staffOptions.map((emp) => (
                <option key={emp.user_id} value={emp.user_id}>
                  {emp.full_name}
                </option>
              ))}
            </Select>
          </FieldControl>
        </Field>
      </td>

      <td className="py-3 pr-2 align-top">
        <Field controlId={`rule-sla-${rule.category}`} className="gap-0">
          <FieldLabel className="sr-only">{`${categoryLabel} SLA hours`}</FieldLabel>
          <FieldControl>
            <Input
              type="text"
              inputMode="numeric"
              value={slaHours}
              onChange={(e) => setSlaHours(e.target.value)}
              disabled={isOffline}
              className="h-8 w-20 bg-card px-2 py-1.5 text-xs text-foreground"
            />
          </FieldControl>
        </Field>
      </td>

      <td className="py-3 pr-2 align-top">
        <Field controlId={`rule-reminder-${rule.category}`} className="gap-0">
          <FieldLabel className="sr-only">{`${categoryLabel} reminder before hours`}</FieldLabel>
          <FieldControl>
            <Input
              type="text"
              inputMode="numeric"
              value={reminderBeforeHours}
              onChange={(e) => setReminderBeforeHours(e.target.value)}
              disabled={isOffline}
              className="h-8 w-20 bg-card px-2 py-1.5 text-xs text-foreground"
            />
          </FieldControl>
        </Field>
      </td>

      <td className="py-3 pr-2 align-top">
        <Field controlId={`rule-reopen-${rule.category}`} className="gap-0">
          <FieldLabel className="sr-only">{`${categoryLabel} reopen window days`}</FieldLabel>
          <FieldControl>
            <Input
              type="text"
              inputMode="numeric"
              value={reopenDays}
              onChange={(e) => setReopenDays(e.target.value)}
              disabled={isOffline}
              className="h-8 w-20 bg-card px-2 py-1.5 text-xs text-foreground"
            />
          </FieldControl>
        </Field>
      </td>

      <td className="py-3 align-top text-right">
        <Button
          type="button"
          size="sm"
          disabled={updateRule.isPending || isOffline}
          onClick={() => void handleSave()}
          aria-label={`Save ${categoryLabel} rule`}
          className="h-7 px-2.5 text-xs bg-primary text-primary-foreground hover:bg-primary-hover inline-flex items-center gap-1"
        >
          <Save className="h-3 w-3" aria-hidden="true" />
          {updateRule.isPending ? "Saving..." : "Save"}
        </Button>
      </td>
    </tr>
  );
}

interface AssignmentRulesTabProps {
  rules: TicketAssignmentRule[];
  isLoading: boolean;
  staffOptions: StaffAssigneeOption[];
  isOffline: boolean;
}

export function AssignmentRulesTab({
  rules,
  isLoading,
  staffOptions,
  isOffline,
}: AssignmentRulesTabProps) {
  return (
    <Card className="border border-border bg-card shadow-sm">
      <CardHeader>
        <div className="flex items-center gap-2">
          <Settings2 className="h-4 w-4 text-primary" aria-hidden="true" />
          <div>
            <CardTitle className="text-base text-foreground">
              Category Routing &amp; SLA Rules
            </CardTitle>
            <CardDescription className="text-xs">
              Configure default assignee roles, specific owners, SLA deadlines, reminder lead time,
              and post-resolution reopen windows per Helpdesk category.
            </CardDescription>
          </div>
        </div>
      </CardHeader>

      <CardContent>
        {isLoading ? (
          <p className="py-8 text-center text-xs text-muted-foreground">
            Loading category routing rules...
          </p>
        ) : rules.length === 0 ? (
          <p className="py-8 text-center text-xs text-muted-foreground">
            No assignment rules configured yet.
          </p>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-left border-collapse">
              <thead>
                <tr className="border-b border-border text-[11px] font-semibold uppercase tracking-wide text-muted-foreground">
                  <th className="py-2 pr-3">Category</th>
                  <th className="py-2 pr-2">Default Role</th>
                  <th className="py-2 pr-2">Default Assignee</th>
                  <th className="py-2 pr-2">SLA (hrs)</th>
                  <th className="py-2 pr-2">Reminder (hrs)</th>
                  <th className="py-2 pr-2">Reopen (days)</th>
                  <th className="py-2 text-right">Action</th>
                </tr>
              </thead>
              <tbody>
                {rules.map((rule) => (
                  <AssignmentRuleRow
                    key={`${rule.category}-${rule.updated_at}`}
                    rule={rule}
                    staffOptions={staffOptions}
                    isOffline={isOffline}
                  />
                ))}
              </tbody>
            </table>
          </div>
        )}
      </CardContent>
    </Card>
  );
}
