"use client";

import React, { useMemo } from "react";
import { AlertTriangle, Search } from "lucide-react";
import type { Ticket, TicketCategory, TicketPriority, TicketStatus } from "@agentic-hr/contracts";
import {
  CATEGORY_LABELS,
  PRIORITY_LABELS,
  STATUS_LABELS,
  TICKET_CATEGORIES,
  TICKET_PRIORITIES,
  TICKET_STATUSES,
  TicketCategoryBadge,
  TicketPriorityBadge,
  TicketSlaBadge,
  TicketStatusBadge,
  isTicketSlaBreached,
  useClientNowMs,
} from "@/components/helpdesk/ticket-status-badges";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Field, FieldControl, FieldLabel } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { Select } from "@/components/ui/select";
import { LangText } from "@/components/ui/lang-text";
import { useFormatters } from "@/hooks/use-formatters";

export interface StaffQueueFilters {
  status: TicketStatus | "";
  category: TicketCategory | "";
  priority: TicketPriority | "";
  search: string;
}

interface StaffQueueTabProps {
  tickets: Ticket[];
  isLoading: boolean;
  selectedTicketId: string | null;
  filters: StaffQueueFilters;
  onFiltersChange: (next: StaffQueueFilters) => void;
  onSelectTicket: (ticketId: string) => void;
}

export function StaffQueueTab({
  tickets,
  isLoading,
  selectedTicketId,
  filters,
  onFiltersChange,
  onSelectTicket,
}: StaffQueueTabProps) {
  const { formatDateTime } = useFormatters();
  const nowMs = useClientNowMs();

  const filteredTickets = useMemo(() => {
    const q = filters.search.trim().toLowerCase();
    return tickets.filter((t) => {
      if (filters.status && t.status !== filters.status) return false;
      if (filters.category && t.category !== filters.category) return false;
      if (filters.priority && t.priority !== filters.priority) return false;
      if (!q) return true;
      return (
        t.ticket_number.toLowerCase().includes(q) ||
        t.subject.toLowerCase().includes(q) ||
        t.description.toLowerCase().includes(q)
      );
    });
  }, [tickets, filters]);

  return (
    <Card className="border border-border bg-card shadow-sm">
      <CardHeader className="space-y-3">
        <div>
          <CardTitle className="text-base text-foreground">
            Helpdesk Staff Queue ({filteredTickets.length})
          </CardTitle>
          <CardDescription className="text-xs">
            Triage employee requests, watch SLA breach risks, and post public replies or internal
            notes.
          </CardDescription>
        </div>

        <div role="search" className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-2">
          <div className="relative">
            <Search
              className="h-3.5 w-3.5 text-muted-foreground absolute left-2.5 top-1/2 -translate-y-1/2 pointer-events-none z-10"
              aria-hidden="true"
            />
            <Field className="gap-0">
              <FieldLabel className="sr-only">Search staff queue</FieldLabel>
              <FieldControl>
                <Input
                  type="search"
                  dir="auto"
                  placeholder="Search TKT- or subject..."
                  value={filters.search}
                  onChange={(e) => onFiltersChange({ ...filters, search: e.target.value })}
                  className="h-8 bg-card pl-8 pr-2.5 py-1.5 text-xs text-foreground"
                />
              </FieldControl>
            </Field>
          </div>

          <Field className="gap-0">
            <FieldLabel className="sr-only">Filter queue by status</FieldLabel>
            <FieldControl>
              <Select
                value={filters.status}
                onChange={(e) =>
                  onFiltersChange({ ...filters, status: e.target.value as TicketStatus | "" })
                }
                className="h-8 bg-card px-2.5 py-1.5 text-xs text-foreground"
              >
                <option value="">All Statuses</option>
                {TICKET_STATUSES.map((st) => (
                  <option key={st} value={st}>
                    {STATUS_LABELS[st]}
                  </option>
                ))}
              </Select>
            </FieldControl>
          </Field>

          <Field className="gap-0">
            <FieldLabel className="sr-only">Filter queue by category</FieldLabel>
            <FieldControl>
              <Select
                value={filters.category}
                onChange={(e) =>
                  onFiltersChange({ ...filters, category: e.target.value as TicketCategory | "" })
                }
                className="h-8 bg-card px-2.5 py-1.5 text-xs text-foreground"
              >
                <option value="">All Categories</option>
                {TICKET_CATEGORIES.map((cat) => (
                  <option key={cat} value={cat}>
                    {CATEGORY_LABELS[cat]}
                  </option>
                ))}
              </Select>
            </FieldControl>
          </Field>

          <Field className="gap-0">
            <FieldLabel className="sr-only">Filter queue by priority</FieldLabel>
            <FieldControl>
              <Select
                value={filters.priority}
                onChange={(e) =>
                  onFiltersChange({ ...filters, priority: e.target.value as TicketPriority | "" })
                }
                className="h-8 bg-card px-2.5 py-1.5 text-xs text-foreground"
              >
                <option value="">All Priorities</option>
                {TICKET_PRIORITIES.map((pri) => (
                  <option key={pri} value={pri}>
                    {PRIORITY_LABELS[pri]}
                  </option>
                ))}
              </Select>
            </FieldControl>
          </Field>
        </div>
      </CardHeader>

      <CardContent className="space-y-2.5">
        {isLoading ? (
          <p className="py-8 text-center text-xs text-muted-foreground">Loading staff queue...</p>
        ) : filteredTickets.length === 0 ? (
          <div className="rounded-small border border-border bg-background px-4 py-8 text-center text-xs text-muted-foreground">
            No tickets matched the active queue filters.
          </div>
        ) : (
          filteredTickets.map((ticket) => {
            const isSelected = ticket.id === selectedTicketId;
            const isBreached = isTicketSlaBreached(ticket, nowMs);

            return (
              <div
                key={ticket.id}
                className={`rounded-medium border p-3.5 transition-colors ${
                  isSelected
                    ? "border-primary bg-info/10"
                    : isBreached
                      ? "border-destructive/30 bg-destructive/10"
                      : "border-border bg-background hover:bg-card"
                }`}
              >
                <div className="flex flex-wrap items-start justify-between gap-2">
                  <div className="space-y-1.5 min-w-0 flex-1">
                    <div className="flex flex-wrap items-center gap-1.5">
                      <span className="font-mono text-xs font-bold text-primary">
                        {ticket.ticket_number}
                      </span>
                      <TicketStatusBadge status={ticket.status} />
                      <TicketPriorityBadge priority={ticket.priority} />
                      <TicketCategoryBadge category={ticket.category} />
                      <TicketSlaBadge ticket={ticket} />
                      {isBreached && (
                        <AlertTriangle
                          className="h-3.5 w-3.5 text-destructive"
                          aria-hidden="true"
                        />
                      )}
                    </div>
                    <p dir="auto" className="text-xs font-bold text-foreground truncate">
                      <LangText as="span">{ticket.subject}</LangText>
                    </p>
                    <p className="text-[11px] text-muted-foreground">
                      SLA Due: {formatDateTime(ticket.sla_due_at)}
                    </p>
                  </div>

                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    onClick={() => onSelectTicket(ticket.id)}
                    aria-label={`Inspect ${ticket.ticket_number}`}
                    className="h-7 px-2.5 text-xs border-primary/40 text-primary hover:bg-info/10"
                  >
                    Inspect
                  </Button>
                </div>
              </div>
            );
          })
        )}
      </CardContent>
    </Card>
  );
}
