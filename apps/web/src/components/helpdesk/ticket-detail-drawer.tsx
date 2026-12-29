"use client";

import React, { useId, useState } from "react";
import {
  Clock,
  Lock,
  MessageSquare,
  RotateCcw,
  Save,
  Send,
  Star,
  UserCheck,
  X,
  XCircle,
} from "lucide-react";
import type { TicketDetail, TicketPriority, TicketStatus } from "@agentic-hr/contracts";
import {
  PRIORITY_LABELS,
  STATUS_LABELS,
  TICKET_PRIORITIES,
  TICKET_STATUSES,
  TicketCategoryBadge,
  TicketPriorityBadge,
  TicketSlaBadge,
  TicketStatusBadge,
  useClientNowMs,
  type StaffAssigneeOption,
} from "@/components/helpdesk/ticket-status-badges";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { CharacterCounter } from "@/components/ui/character-counter";
import { Checkbox } from "@/components/ui/checkbox";
import { Field, FieldControl, FieldError, FieldLabel } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Select } from "@/components/ui/select";
import { StatePanel } from "@/components/ui/state-panel";
import { Textarea } from "@/components/ui/textarea";
import {
  useAddTicketMessage,
  useRateTicket,
  useReopenTicket,
  useTicketDetail,
  useUpdateTicket,
} from "@/hooks/use-tickets";
import { LangText } from "@/components/ui/lang-text";
import { useFormatters } from "@/hooks/use-formatters";
import { formatApiErrorMessage } from "@/lib/api-errors";
import { isAbortError, isOfflineError } from "@/lib/api-request";
import {
  countCodePoints,
  MAX_TICKET_MESSAGE_CHARS,
  MAX_TICKET_RATING_COMMENT_CHARS,
  MAX_TICKET_REOPEN_REASON_CHARS,
  MIN_TICKET_REOPEN_REASON_CHARS,
} from "@/lib/limits";
import { useToastStore } from "@/stores/toast-store";

interface TicketDetailDrawerProps {
  ticketId: string | null;
  currentUserId?: string;
  canHandleTickets: boolean;
  staffOptions: StaffAssigneeOption[];
  isOffline: boolean;
  onClose?: () => void;
}

interface TicketDetailBodyProps {
  ticket: TicketDetail;
  currentUserId?: string;
  canHandleTickets: boolean;
  staffOptions: StaffAssigneeOption[];
  isOffline: boolean;
}

function TicketDetailBody({
  ticket,
  currentUserId,
  canHandleTickets,
  staffOptions,
  isOffline,
}: TicketDetailBodyProps) {
  const nowMs = useClientNowMs();
  const { formatDateTime } = useFormatters();
  const pushToast = useToastStore((s) => s.pushToast);

  const updateTicket = useUpdateTicket();
  const addMessage = useAddTicketMessage();
  const rateTicket = useRateTicket();
  const reopenTicket = useReopenTicket();

  const statusSelectId = useId();
  const prioritySelectId = useId();
  const assigneeSelectId = useId();
  const replyInputId = useId();
  const internalNoteCheckId = useId();
  const reopenReasonId = useId();

  const [staffStatus, setStaffStatus] = useState<TicketStatus>(ticket.status);
  const [staffPriority, setStaffPriority] = useState<TicketPriority>(ticket.priority);
  const [staffAssignee, setStaffAssignee] = useState<string>(ticket.assigned_to_user_id ?? "");

  const [replyBody, setReplyBody] = useState("");
  const [isInternalNote, setIsInternalNote] = useState(false);

  const [selectedRating, setSelectedRating] = useState<number>(ticket.satisfaction_rating ?? 5);
  const [ratingComment, setRatingComment] = useState("");
  const [reopenReason, setReopenReason] = useState("");
  const [actionError, setActionError] = useState<string | null>(null);

  const isRequester = !currentUserId || ticket.requester_user_id === currentUserId;
  const isResolvedOrClosed = ticket.status === "resolved" || ticket.status === "closed";

  const reopenExpiryMs = ticket.reopen_until ? Date.parse(ticket.reopen_until) : Number.NaN;
  const isReopenExpired = Boolean(
    nowMs !== null &&
    ticket.reopen_until &&
    Number.isFinite(reopenExpiryMs) &&
    nowMs > reopenExpiryMs
  );

  // Defensive visibility enforcement: plain employees NEVER see internal notes
  const visibleMessages = (ticket.messages ?? []).filter((m) =>
    canHandleTickets ? true : !m.is_internal
  );

  const assigneeMatch = staffOptions.find((emp) => emp.user_id === ticket.assigned_to_user_id);
  const assigneeLabel = assigneeMatch
    ? assigneeMatch.full_name
    : ticket.assigned_to_user_id
      ? ticket.assigned_to_user_id
      : "Unassigned";

  const handleSaveStaffControls = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!canHandleTickets || updateTicket.isPending || isOffline) return;
    setActionError(null);
    try {
      await updateTicket.mutateAsync({
        ticketId: ticket.id,
        payload: {
          status: staffStatus,
          priority: staffPriority,
          assigned_to_user_id: staffAssignee ? staffAssignee : null,
        },
      });
      pushToast({
        variant: "success",
        title: `Updated ${ticket.ticket_number}`,
        description: `Status: ${STATUS_LABELS[staffStatus]}, Priority: ${PRIORITY_LABELS[staffPriority]}.`,
      });
    } catch (err: unknown) {
      if (isAbortError(err)) return;
      setActionError(formatApiErrorMessage(err, "Failed to update ticket."));
    }
  };

  const handlePostReply = async (e: React.FormEvent) => {
    e.preventDefault();
    const clean = replyBody.trim();
    if (
      !clean ||
      countCodePoints(replyBody) > MAX_TICKET_MESSAGE_CHARS ||
      addMessage.isPending ||
      isOffline
    ) {
      return;
    }
    setActionError(null);
    try {
      await addMessage.mutateAsync({
        ticketId: ticket.id,
        payload: {
          body: clean,
          is_internal: canHandleTickets ? isInternalNote : false,
        },
      });
      const wasInternal = canHandleTickets && isInternalNote;
      setReplyBody("");
      setIsInternalNote(false);
      pushToast({
        variant: "success",
        title: wasInternal ? "Internal note added" : "Reply posted",
        description: `Updated thread for ${ticket.ticket_number}.`,
      });
    } catch (err: unknown) {
      if (isAbortError(err)) return;
      setActionError(formatApiErrorMessage(err, "Failed to post ticket message."));
    }
  };

  const handleRateSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (
      rateTicket.isPending ||
      isOffline ||
      countCodePoints(ratingComment) > MAX_TICKET_RATING_COMMENT_CHARS
    ) {
      return;
    }
    setActionError(null);
    try {
      await rateTicket.mutateAsync({
        ticketId: ticket.id,
        payload: {
          satisfaction_rating: selectedRating,
          satisfaction_comment: ratingComment.trim() || null,
        },
      });
      pushToast({
        variant: "success",
        title: `Thank you for rating ${ticket.ticket_number}`,
        description: `Recorded ${selectedRating}/5 satisfaction score.`,
      });
    } catch (err: unknown) {
      if (isAbortError(err)) return;
      setActionError(formatApiErrorMessage(err, "Failed to submit ticket rating."));
    }
  };

  const handleReopenSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    const cleanReason = reopenReason.trim();
    const reasonLen = countCodePoints(cleanReason);
    if (
      reasonLen < MIN_TICKET_REOPEN_REASON_CHARS ||
      countCodePoints(reopenReason) > MAX_TICKET_REOPEN_REASON_CHARS ||
      reopenTicket.isPending ||
      isOffline ||
      isReopenExpired
    ) {
      return;
    }
    setActionError(null);
    try {
      await reopenTicket.mutateAsync({
        ticketId: ticket.id,
        payload: { reason: cleanReason },
      });
      setReopenReason("");
      pushToast({
        variant: "success",
        title: `Reopened ${ticket.ticket_number}`,
        description: "The ticket is now open again and SLA tracking has resumed.",
      });
    } catch (err: unknown) {
      if (isAbortError(err)) return;
      setActionError(formatApiErrorMessage(err, "Failed to reopen ticket."));
    }
  };

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center gap-2">
        <span className="font-mono text-xs font-bold text-primary">{ticket.ticket_number}</span>
        <TicketStatusBadge status={ticket.status} />
        <TicketPriorityBadge priority={ticket.priority} />
        <TicketCategoryBadge category={ticket.category} />
        <TicketSlaBadge ticket={ticket} />
      </div>

      <div>
        <LangText as="h3" className="text-sm font-bold text-foreground">
          {ticket.subject}
        </LangText>
        <LangText
          as="p"
          className="mt-1.5 rounded-small border border-border bg-background px-3 py-2.5 text-xs text-foreground leading-relaxed whitespace-pre-wrap"
        >
          {ticket.description}
        </LangText>
      </div>

      <div className="grid grid-cols-1 sm:grid-cols-2 gap-2 text-[11px] text-muted-foreground rounded-small border border-border bg-card p-3">
        <div className="flex items-center gap-1.5">
          <Clock className="h-3.5 w-3.5 text-primary" aria-hidden="true" />
          <span>
            SLA Due:{" "}
            <strong className="text-foreground">{formatDateTime(ticket.sla_due_at)}</strong>
          </span>
        </div>
        <div className="flex items-center gap-1.5">
          <UserCheck className="h-3.5 w-3.5 text-primary" aria-hidden="true" />
          <span>
            Assignee: <strong className="text-foreground">{assigneeLabel}</strong>
          </span>
        </div>
        <div>
          Source: <strong className="text-foreground">{ticket.source}</strong>
        </div>
        <div>
          Created: <strong className="text-foreground">{formatDateTime(ticket.created_at)}</strong>
        </div>
      </div>

      {actionError && (
        <div
          role="alert"
          className="flex items-center gap-2 rounded-small border border-destructive/30 bg-destructive/10 px-3 py-2 text-xs text-destructive"
        >
          <XCircle className="h-4 w-4 text-destructive shrink-0" aria-hidden="true" />
          <span>{actionError}</span>
        </div>
      )}

      {canHandleTickets && (
        <form
          onSubmit={handleSaveStaffControls}
          className="rounded-small border border-primary/30 bg-info/10 p-3 space-y-2.5"
        >
          <fieldset className="space-y-2">
            <legend className="text-xs font-bold text-foreground">Helpdesk Staff Controls</legend>
            <div className="grid grid-cols-1 sm:grid-cols-3 gap-2">
              <Field controlId={statusSelectId} className="gap-1">
                <FieldLabel className="text-[11px] font-semibold text-foreground">
                  Status
                </FieldLabel>
                <FieldControl>
                  <Select
                    value={staffStatus}
                    onChange={(e) => setStaffStatus(e.target.value as TicketStatus)}
                    disabled={isOffline}
                    className="h-8 bg-card px-2 py-1.5 text-xs text-foreground"
                  >
                    {TICKET_STATUSES.map((st) => (
                      <option key={st} value={st}>
                        {STATUS_LABELS[st]}
                      </option>
                    ))}
                  </Select>
                </FieldControl>
              </Field>

              <Field controlId={prioritySelectId} className="gap-1">
                <FieldLabel className="text-[11px] font-semibold text-foreground">
                  Priority
                </FieldLabel>
                <FieldControl>
                  <Select
                    value={staffPriority}
                    onChange={(e) => setStaffPriority(e.target.value as TicketPriority)}
                    disabled={isOffline}
                    className="h-8 bg-card px-2 py-1.5 text-xs text-foreground"
                  >
                    {TICKET_PRIORITIES.map((pri) => (
                      <option key={pri} value={pri}>
                        {PRIORITY_LABELS[pri]}
                      </option>
                    ))}
                  </Select>
                </FieldControl>
              </Field>

              <Field controlId={assigneeSelectId} className="gap-1">
                <FieldLabel className="text-[11px] font-semibold text-foreground">
                  Assignee
                </FieldLabel>
                <FieldControl>
                  <Select
                    value={staffAssignee}
                    onChange={(e) => setStaffAssignee(e.target.value)}
                    disabled={isOffline}
                    className="h-8 bg-card px-2 py-1.5 text-xs text-foreground"
                  >
                    <option value="">Unassigned</option>
                    {staffOptions.map((emp) => (
                      <option key={emp.user_id} value={emp.user_id}>
                        {emp.full_name}
                      </option>
                    ))}
                  </Select>
                </FieldControl>
              </Field>
            </div>
          </fieldset>

          <div className="flex justify-end">
            <Button
              type="submit"
              size="sm"
              disabled={updateTicket.isPending || isOffline}
              className="h-7 px-3 text-xs bg-primary text-primary-foreground hover:bg-primary-hover inline-flex items-center gap-1"
            >
              <Save className="h-3 w-3" aria-hidden="true" />
              {updateTicket.isPending ? "Updating..." : "Save Changes"}
            </Button>
          </div>
        </form>
      )}

      {/* Conversation Thread */}
      <div className="space-y-2">
        <p className="text-xs font-bold text-foreground flex items-center gap-1.5">
          <MessageSquare className="h-3.5 w-3.5 text-primary" aria-hidden="true" />
          Ticket Thread ({visibleMessages.length})
        </p>

        {visibleMessages.length === 0 ? (
          <p className="rounded-small border border-border bg-background px-3 py-4 text-center text-xs text-muted-foreground">
            No replies yet.
          </p>
        ) : (
          <div
            tabIndex={0}
            role="region"
            aria-label="Ticket conversation thread"
            className="space-y-2 max-h-[260px] overflow-y-auto pr-1 rounded-small focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            {visibleMessages.map((msg) => (
              <div
                key={msg.id}
                className={`rounded-small border p-3 space-y-1 text-xs ${
                  msg.is_internal ? "border-warning/30 bg-warning/10" : "border-border bg-card"
                }`}
              >
                <div className="flex flex-wrap items-center justify-between gap-2 text-[10px] text-muted-foreground">
                  <div className="flex items-center gap-1.5">
                    {msg.is_internal && (
                      <Badge
                        variant="warning"
                        className="text-[10px] inline-flex items-center gap-1"
                      >
                        <Lock className="h-2.5 w-2.5" aria-hidden="true" />
                        Internal Only
                      </Badge>
                    )}
                    <span>{formatDateTime(msg.created_at)}</span>
                  </div>
                </div>
                <LangText as="p" className="text-foreground whitespace-pre-wrap leading-relaxed">
                  {msg.body}
                </LangText>
              </div>
            ))}
          </div>
        )}

        <form noValidate onSubmit={handlePostReply} className="space-y-2 pt-1">
          <Field controlId={replyInputId} className="gap-1">
            <FieldLabel className="sr-only">Ticket reply message</FieldLabel>
            <FieldControl>
              <Textarea
                dir="auto"
                rows={2}
                placeholder={
                  canHandleTickets && isInternalNote
                    ? "Write an internal staff-only note (hidden from requester)..."
                    : "Write a reply..."
                }
                value={replyBody}
                onChange={(e) => setReplyBody(e.target.value)}
                disabled={isOffline}
                className="min-h-[60px] bg-card px-3 py-2 text-xs text-foreground"
              />
            </FieldControl>
            <div className="flex items-center justify-between gap-2">
              <FieldError announce="assertive">
                {countCodePoints(replyBody) > MAX_TICKET_MESSAGE_CHARS
                  ? `Reply must be at most ${MAX_TICKET_MESSAGE_CHARS.toLocaleString("en-US")} characters.`
                  : null}
              </FieldError>
              <CharacterCounter
                current={countCodePoints(replyBody)}
                max={MAX_TICKET_MESSAGE_CHARS}
              />
            </div>
          </Field>

          <div className="flex flex-wrap items-center justify-between gap-2">
            {canHandleTickets ? (
              <div className="inline-flex items-center gap-2">
                <Checkbox
                  id={internalNoteCheckId}
                  checked={isInternalNote}
                  onCheckedChange={(checked) => setIsInternalNote(checked === true)}
                />
                <Label
                  htmlFor={internalNoteCheckId}
                  className="cursor-pointer text-xs text-foreground"
                >
                  Internal Note (Staff Only)
                </Label>
              </div>
            ) : (
              <span />
            )}

            <Button
              type="submit"
              size="sm"
              disabled={
                addMessage.isPending ||
                isOffline ||
                !replyBody.trim() ||
                countCodePoints(replyBody) > MAX_TICKET_MESSAGE_CHARS
              }
              className="h-8 px-3 text-xs bg-sidebar text-sidebar-foreground hover:bg-primary hover:text-primary-foreground inline-flex items-center gap-1"
            >
              <Send className="h-3 w-3" aria-hidden="true" />
              {addMessage.isPending
                ? "Posting..."
                : canHandleTickets && isInternalNote
                  ? "Add Internal Note"
                  : "Send Reply"}
            </Button>
          </div>
        </form>
      </div>

      {/* Requester CSAT Close Rating & Window-Enforced Reopen */}
      {isResolvedOrClosed && isRequester && (
        <div className="space-y-3 border-t border-border pt-3">
          {ticket.satisfaction_rating ? (
            <div className="rounded-small border border-success/30 bg-success/10 px-3 py-2.5 text-xs text-success">
              <p className="font-semibold">
                Satisfaction Rating Recorded: {ticket.satisfaction_rating} / 5
              </p>
              {ticket.satisfaction_comment && (
                <p dir="auto" className="mt-0.5 text-[11px] opacity-90">
                  {ticket.satisfaction_comment}
                </p>
              )}
            </div>
          ) : (
            <form
              noValidate
              onSubmit={handleRateSubmit}
              className="rounded-small border border-border bg-background p-3 space-y-2.5"
            >
              <fieldset className="space-y-2">
                <legend className="text-xs font-bold text-foreground">
                  Rate Support Experience (1–5)
                </legend>
                <div className="flex items-center gap-1">
                  {[1, 2, 3, 4, 5].map((star) => (
                    <button
                      key={star}
                      type="button"
                      aria-label={`Rate ${star} star${star > 1 ? "s" : ""}`}
                      aria-pressed={selectedRating === star}
                      onClick={() => setSelectedRating(star)}
                      className={`rounded-small p-1.5 transition-colors ${
                        star <= selectedRating
                          ? "text-warning bg-warning/10 border border-warning/30"
                          : "text-muted-foreground/60 bg-card border border-border"
                      }`}
                    >
                      <Star className="h-4 w-4 fill-current" aria-hidden="true" />
                    </button>
                  ))}
                  <span className="ml-2 text-xs font-semibold text-foreground">
                    {selectedRating} / 5
                  </span>
                </div>
              </fieldset>
              <Field className="gap-1">
                <FieldLabel className="sr-only">Satisfaction comment</FieldLabel>
                <FieldControl>
                  <Input
                    type="text"
                    dir="auto"
                    placeholder="Optional feedback comment..."
                    value={ratingComment}
                    onChange={(e) => setRatingComment(e.target.value)}
                    disabled={isOffline}
                    className="h-8 bg-card px-2.5 py-1.5 text-xs text-foreground"
                  />
                </FieldControl>
                <div className="flex items-center justify-between gap-2">
                  <FieldError announce="assertive">
                    {countCodePoints(ratingComment) > MAX_TICKET_RATING_COMMENT_CHARS
                      ? `Comment must be at most ${MAX_TICKET_RATING_COMMENT_CHARS.toLocaleString("en-US")} characters.`
                      : null}
                  </FieldError>
                  <CharacterCounter
                    current={countCodePoints(ratingComment)}
                    max={MAX_TICKET_RATING_COMMENT_CHARS}
                  />
                </div>
              </Field>
              <Button
                type="submit"
                size="sm"
                disabled={
                  rateTicket.isPending ||
                  isOffline ||
                  countCodePoints(ratingComment) > MAX_TICKET_RATING_COMMENT_CHARS
                }
                className="h-7 px-3 text-xs bg-primary text-primary-foreground hover:bg-primary-hover"
              >
                {rateTicket.isPending ? "Submitting..." : "Submit Rating"}
              </Button>
            </form>
          )}

          <form
            noValidate
            onSubmit={handleReopenSubmit}
            className="rounded-small border border-border bg-card p-3 space-y-2"
          >
            <div className="flex flex-wrap items-center justify-between gap-2">
              <p className="text-xs font-bold text-foreground">Need More Help?</p>
              {ticket.reopen_until && (
                <span className="text-[11px] text-muted-foreground">
                  Reopen window ends: {formatDateTime(ticket.reopen_until)}
                </span>
              )}
            </div>

            {isReopenExpired ? (
              <p className="text-[11px] text-warning">
                The reopen window for this ticket has expired. Please open a new ticket instead.
              </p>
            ) : (
              <div className="flex flex-col sm:flex-row items-start gap-2">
                <Field controlId={reopenReasonId} className="flex-1 w-full gap-1">
                  <FieldLabel className="sr-only">Reopen reason</FieldLabel>
                  <FieldControl>
                    <Input
                      type="text"
                      dir="auto"
                      placeholder="Reason for reopening (min 3 chars)..."
                      value={reopenReason}
                      onChange={(e) => setReopenReason(e.target.value)}
                      disabled={isOffline}
                      className="h-8 bg-card px-2.5 py-1.5 text-xs text-foreground"
                    />
                  </FieldControl>
                  <div className="flex items-center justify-between gap-2">
                    <FieldError announce="assertive">
                      {countCodePoints(reopenReason) > MAX_TICKET_REOPEN_REASON_CHARS
                        ? `Reason must be at most ${MAX_TICKET_REOPEN_REASON_CHARS.toLocaleString("en-US")} characters.`
                        : null}
                    </FieldError>
                    <CharacterCounter
                      current={countCodePoints(reopenReason)}
                      max={MAX_TICKET_REOPEN_REASON_CHARS}
                    />
                  </div>
                </Field>
                <Button
                  type="submit"
                  variant="outline"
                  size="sm"
                  disabled={
                    reopenTicket.isPending ||
                    isOffline ||
                    isReopenExpired ||
                    countCodePoints(reopenReason.trim()) < MIN_TICKET_REOPEN_REASON_CHARS ||
                    countCodePoints(reopenReason) > MAX_TICKET_REOPEN_REASON_CHARS
                  }
                  className="h-8 px-3 text-xs inline-flex items-center gap-1 shrink-0"
                >
                  <RotateCcw className="h-3.5 w-3.5" aria-hidden="true" />
                  {reopenTicket.isPending ? "Reopening..." : "Reopen Ticket"}
                </Button>
              </div>
            )}
          </form>
        </div>
      )}
    </div>
  );
}

export function TicketDetailDrawer({
  ticketId,
  currentUserId,
  canHandleTickets,
  staffOptions,
  isOffline,
  onClose,
}: TicketDetailDrawerProps) {
  const {
    data: ticket,
    isLoading,
    isFetching,
    error,
    refetch,
  } = useTicketDetail(ticketId, {
    enabled: Boolean(ticketId),
  });

  if (!ticketId) {
    return (
      <Card className="border border-border bg-card shadow-sm">
        <CardHeader>
          <CardTitle className="text-sm text-foreground">Ticket Detail</CardTitle>
          <CardDescription className="text-xs">
            Select any ticket from the list to view SLA timers, thread replies, and actions.
          </CardDescription>
        </CardHeader>
      </Card>
    );
  }

  return (
    <Card className="border border-border bg-card shadow-sm">
      <CardHeader className="border-b border-border pb-3">
        <div className="flex items-center justify-between gap-2">
          <div>
            <CardTitle className="text-sm text-foreground">Ticket Inspection</CardTitle>
            <CardDescription className="text-[11px]">
              Real-time SLA status, replies, and resolution controls.
            </CardDescription>
          </div>
          {onClose && (
            <button
              type="button"
              onClick={onClose}
              aria-label="Close ticket detail"
              className="rounded-small p-1 text-muted-foreground hover:bg-muted hover:text-foreground"
            >
              <X className="h-4 w-4" aria-hidden="true" />
            </button>
          )}
        </div>
      </CardHeader>

      <CardContent className="pt-4">
        {isLoading ? (
          <p
            role="status"
            aria-live="polite"
            className="py-8 text-center text-xs text-muted-foreground"
          >
            Loading ticket details...
          </p>
        ) : error && isOfflineError(error) ? (
          <StatePanel
            variant="offline"
            title="Can't load ticket details"
            actionLabel="Retry"
            onAction={() => void refetch()}
            actionLoading={isFetching}
          />
        ) : error && !isAbortError(error) ? (
          <div
            role="alert"
            className="flex items-center gap-2 rounded-small border border-destructive/30 bg-destructive/10 px-3 py-2 text-xs text-destructive"
          >
            <XCircle className="h-4 w-4 text-destructive shrink-0" aria-hidden="true" />
            <span>{formatApiErrorMessage(error, "Failed to load ticket details.")}</span>
          </div>
        ) : !ticket ? (
          <p className="py-8 text-center text-xs text-muted-foreground">Ticket not found.</p>
        ) : (
          <TicketDetailBody
            key={`${ticket.id}:${ticket.updated_at}`}
            ticket={ticket}
            currentUserId={currentUserId}
            canHandleTickets={canHandleTickets}
            staffOptions={staffOptions}
            isOffline={isOffline}
          />
        )}
      </CardContent>
    </Card>
  );
}
