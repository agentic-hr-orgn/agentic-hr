"use client";

import React, { useState } from "react";
import Link from "next/link";
import {
  AlertCircle,
  ArrowRight,
  CalendarPlus,
  Check,
  HelpCircle,
  Ticket as TicketIcon,
  ThumbsDown,
  ThumbsUp,
  Wrench,
} from "lucide-react";
import type { ChatMessage, FeedbackRating } from "@agentic-hr/contracts";
import { CitationChips } from "@/components/chat/citation-chips";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { CharacterCounter } from "@/components/ui/character-counter";
import { Field, FieldControl, FieldError, FieldLabel } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { LangText } from "@/components/ui/lang-text";
import { useFormatters } from "@/hooks/use-formatters";
import { countCodePoints, MAX_FEEDBACK_COMMENT_CHARS } from "@/lib/limits";

const STREAMING_NODE_LABELS: Record<string, string> = {
  classify: "Understanding your question...",
  rewrite: "Resolving conversation context...",
  retrieve: "Searching approved policies...",
  grade: "Verifying relevant policy clauses...",
  reformulate: "Refining bilingual search terms...",
  answer: "Drafting grounded answer...",
  verify: "Checking citations against source chunks...",
  tools: "Running server-verified account lookup...",
  handoff_leave: "Preparing structured leave intake...",
  abstain: "Opening an HR follow-up ticket...",
};

interface ChatMessageBubbleProps {
  message: ChatMessage;
  isStreaming?: boolean;
  streamingNode?: string | null;
  currentRating?: FeedbackRating | null;
  isFeedbackPending?: boolean;
  isAskHrPending?: boolean;
  isOffline?: boolean;
  onFeedback?: (
    messageId: string,
    rating: FeedbackRating,
    comment?: string
  ) => Promise<void> | void;
  onAskHr?: (messageId: string) => Promise<void> | void;
}

function asRecord(val: unknown): Record<string, unknown> | null {
  return val && typeof val === "object" && !Array.isArray(val)
    ? (val as Record<string, unknown>)
    : null;
}

export function ChatMessageBubble({
  message,
  isStreaming = false,
  streamingNode = null,
  currentRating = null,
  isFeedbackPending = false,
  isAskHrPending = false,
  isOffline = false,
  onFeedback,
  onAskHr,
}: ChatMessageBubbleProps) {
  const { formatDateTime } = useFormatters();
  const [showDownComment, setShowDownComment] = useState(false);
  const [downComment, setDownComment] = useState("");
  const isUser = message.role === "user";

  if (isUser) {
    return (
      <div className="flex justify-end">
        <div className="max-w-[82%] rounded-medium bg-primary px-4 py-3 text-primary-foreground shadow-sm">
          <LangText as="p" className="text-xs leading-relaxed whitespace-pre-wrap">
            {message.content}
          </LangText>
          <p className="mt-1.5 text-[10px] text-primary-foreground text-right">
            {formatDateTime(message.created_at)}
          </p>
        </div>
      </div>
    );
  }

  const handoffRoot = asRecord(message.handoff_payload);
  const handoffExtracted = asRecord(handoffRoot?.extracted) ?? handoffRoot;
  const confirmCard = asRecord(handoffRoot?.confirm_card);
  const handoffStatus = typeof handoffRoot?.status === "string" ? handoffRoot.status : null;
  const clarifyingQuestion =
    typeof handoffRoot?.clarifying_question === "string" ? handoffRoot.clarifying_question : null;
  const prefillUrl =
    typeof handoffRoot?.prefill_url === "string" && handoffRoot.prefill_url.trim()
      ? handoffRoot.prefill_url
      : "/leave";

  const leaveTypeLabel =
    (typeof confirmCard?.leave_type_name === "string" && confirmCard.leave_type_name) ||
    (typeof handoffExtracted?.leave_type_code === "string" && handoffExtracted.leave_type_code) ||
    null;
  const startDate =
    typeof handoffExtracted?.start_date === "string" ? handoffExtracted.start_date : null;
  const endDate = typeof handoffExtracted?.end_date === "string" ? handoffExtracted.end_date : null;
  const leaveReason = typeof handoffExtracted?.reason === "string" ? handoffExtracted.reason : null;
  const workingDays =
    confirmCard?.working_days !== undefined && confirmCard?.working_days !== null
      ? String(confirmCard.working_days)
      : null;

  const ticketHref = message.ticket_id
    ? `/helpdesk?ticket=${encodeURIComponent(message.ticket_id)}`
    : "/helpdesk";

  const streamingStatusText = streamingNode
    ? STREAMING_NODE_LABELS[streamingNode] || `Running ${streamingNode}...`
    : "Connecting to Policy Brain...";

  const commentChars = countCodePoints(downComment);
  const isCommentOverLimit = commentChars > MAX_FEEDBACK_COMMENT_CHARS;
  const commentError = isCommentOverLimit
    ? `Comment must be ${MAX_FEEDBACK_COMMENT_CHARS.toLocaleString("en-US")} characters or fewer.`
    : null;

  const handleDownSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!onFeedback || isCommentOverLimit) return;
    await onFeedback(message.id, "down", downComment.trim() || undefined);
    setShowDownComment(false);
    setDownComment("");
  };

  return (
    <div className="flex justify-start">
      <div className="w-full max-w-[90%] rounded-medium border border-border bg-card px-4 py-3.5 text-foreground shadow-sm space-y-2.5">
        <div className="flex flex-wrap items-center justify-between gap-2 text-[11px] text-muted-foreground">
          <div className="flex flex-wrap items-center gap-1.5">
            <span className="font-bold text-foreground">Policy Brain</span>
            <Badge variant="outline" className="text-[10px] uppercase">
              {message.language}
            </Badge>
            {message.intent && (
              <Badge variant="secondary" className="text-[10px]">
                {message.intent}
              </Badge>
            )}
          </div>
          <span>{formatDateTime(message.created_at)}</span>
        </div>

        {isStreaming && !message.content && (
          <p className="text-xs italic text-primary" aria-live="polite">
            {streamingStatusText}
          </p>
        )}

        {(message.content || isStreaming) && (
          <LangText
            as="div"
            text={message.content}
            className="text-xs leading-relaxed text-foreground whitespace-pre-wrap"
          >
            {message.content}
            {isStreaming && (
              <span
                aria-label="Streaming response"
                className="ml-1 inline-block h-3.5 w-1.5 animate-pulse bg-primary align-middle"
              />
            )}
          </LangText>
        )}

        {isStreaming && message.content && streamingNode && (
          <p className="text-[10px] text-muted-foreground">{streamingStatusText}</p>
        )}

        {message.tool_calls && message.tool_calls.length > 0 && (
          <div className="flex flex-wrap gap-1.5 pt-0.5">
            {message.tool_calls.map((tc, idx) => (
              <span
                key={`${tc.tool_name}-${idx}`}
                className={`inline-flex items-center gap-1 rounded-small border px-2 py-0.5 text-[10px] font-medium ${
                  tc.status === "denied"
                    ? "border-warning/30 bg-warning/10 text-warning"
                    : tc.status === "error"
                      ? "border-destructive/30 bg-destructive/10 text-destructive"
                      : "border-border bg-background text-foreground"
                }`}
              >
                <Wrench className="h-3 w-3 text-primary" aria-hidden="true" />
                {tc.tool_name} ({tc.status})
              </span>
            ))}
          </div>
        )}

        <CitationChips citations={message.citations ?? []} />

        {(message.abstained || message.ticket_id) && (
          <div
            role="status"
            className="flex flex-wrap items-center justify-between gap-2 rounded-small border border-warning/30 bg-warning/10 px-3 py-2 text-xs text-warning"
          >
            <div className="flex items-center gap-2">
              <AlertCircle className="h-4 w-4 text-warning shrink-0" aria-hidden="true" />
              <span>
                {message.abstained
                  ? "No verified policy clause covered this question. Escalated to HR."
                  : "HR follow-up ticket linked to this answer."}
              </span>
            </div>
            {message.ticket_number && (
              <Link
                href={ticketHref}
                className="inline-flex items-center gap-1 rounded-full border border-primary/40 bg-card px-2.5 py-0.5 text-[11px] font-bold text-primary hover:bg-info/10"
              >
                <TicketIcon className="h-3 w-3" aria-hidden="true" />
                {message.ticket_number}
              </Link>
            )}
          </div>
        )}

        {handoffRoot && (
          <div className="rounded-small border border-primary/30 bg-info/10 p-3 space-y-2 text-xs">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="font-bold text-foreground inline-flex items-center gap-1.5">
                <CalendarPlus className="h-4 w-4 text-primary" aria-hidden="true" />
                Leave Request Handoff
              </span>
              {handoffStatus && (
                <Badge variant="outline" className="text-[10px] bg-card">
                  {handoffStatus === "ready_to_confirm"
                    ? "Ready to Confirm"
                    : handoffStatus === "needs_clarification"
                      ? "Needs Details"
                      : handoffStatus}
                </Badge>
              )}
            </div>

            {handoffStatus === "needs_clarification" && clarifyingQuestion && (
              <p dir="auto" className="text-warning font-medium">
                {clarifyingQuestion}
              </p>
            )}

            <div className="flex flex-wrap gap-x-4 gap-y-1 text-[11px] text-foreground">
              {leaveTypeLabel && (
                <span>
                  Type: <strong>{leaveTypeLabel}</strong>
                </span>
              )}
              {startDate && (
                <span>
                  Dates:{" "}
                  <strong>
                    {startDate}
                    {endDate && endDate !== startDate ? ` to ${endDate}` : ""}
                  </strong>
                </span>
              )}
              {workingDays && (
                <span>
                  Working days: <strong>{workingDays}</strong>
                </span>
              )}
              {leaveReason && (
                <span>
                  Reason: <strong>{leaveReason}</strong>
                </span>
              )}
            </div>

            <div>
              <Link
                href={prefillUrl}
                className="inline-flex items-center gap-1 text-[11px] font-semibold text-primary hover:underline"
              >
                Continue in Leave Workspace
                <ArrowRight className="h-3 w-3" aria-hidden="true" />
              </Link>
            </div>
          </div>
        )}

        {!isStreaming && (
          <div className="flex flex-wrap items-center justify-between gap-2 border-t border-border/60 pt-2">
            <div className="flex items-center gap-1.5">
              <Button
                type="button"
                variant="outline"
                size="sm"
                aria-label="Thumbs Up — Helpful"
                aria-pressed={currentRating === "up"}
                disabled={isFeedbackPending || isOffline || !onFeedback}
                onClick={() => onFeedback?.(message.id, "up")}
                className={`h-7 px-2 text-[11px] inline-flex items-center gap-1 ${
                  currentRating === "up"
                    ? "border-success bg-success/10 text-success"
                    : "text-muted-foreground"
                }`}
              >
                <ThumbsUp className="h-3 w-3" aria-hidden="true" />
                Helpful
              </Button>
              <Button
                type="button"
                variant="outline"
                size="sm"
                aria-label="Thumbs Down — Needs Improvement"
                aria-pressed={currentRating === "down"}
                disabled={isFeedbackPending || isOffline || !onFeedback}
                onClick={() => {
                  setShowDownComment(true);
                  void onFeedback?.(message.id, "down");
                }}
                className={`h-7 px-2 text-[11px] inline-flex items-center gap-1 ${
                  currentRating === "down"
                    ? "border-destructive bg-destructive/10 text-destructive"
                    : "text-muted-foreground"
                }`}
              >
                <ThumbsDown className="h-3 w-3" aria-hidden="true" />
                Needs Improvement
              </Button>
            </div>

            {!message.ticket_id ? (
              <Button
                type="button"
                variant="outline"
                size="sm"
                disabled={isAskHrPending || isOffline || !onAskHr}
                onClick={() => onAskHr?.(message.id)}
                className="h-7 px-2.5 text-[11px] border-primary/40 text-primary hover:bg-info/10 inline-flex items-center gap-1"
              >
                <HelpCircle className="h-3 w-3" aria-hidden="true" />
                {isAskHrPending ? "Escalating..." : "Ask HR"}
              </Button>
            ) : (
              <span className="inline-flex items-center gap-1 text-[11px] font-medium text-success">
                <Check className="h-3.5 w-3.5" aria-hidden="true" />
                HR Ticket Created
              </span>
            )}
          </div>
        )}

        {showDownComment && !isStreaming && onFeedback && (
          <form
            noValidate
            onSubmit={handleDownSubmit}
            className="flex flex-wrap items-start gap-2 rounded-small border border-border bg-background p-2"
          >
            <Field className="flex-1 min-w-[180px] gap-1">
              <FieldLabel className="sr-only">Feedback comment</FieldLabel>
              <FieldControl>
                <Input
                  type="text"
                  dir="auto"
                  placeholder="What was missing or unclear? (optional)"
                  value={downComment}
                  onChange={(e) => setDownComment(e.target.value)}
                  className="h-7 bg-card px-2.5 py-1 text-xs"
                />
              </FieldControl>
              <div className="flex items-center justify-between gap-2">
                <FieldError announce="assertive">{commentError}</FieldError>
                <CharacterCounter current={commentChars} max={MAX_FEEDBACK_COMMENT_CHARS} />
              </div>
            </Field>
            <Button
              type="submit"
              size="sm"
              disabled={isFeedbackPending || isOffline || isCommentOverLimit}
              className="h-7 px-2.5 text-[11px] bg-sidebar text-sidebar-foreground hover:bg-primary hover:text-primary-foreground"
            >
              Submit Feedback
            </Button>
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={() => setShowDownComment(false)}
              className="h-7 px-2 text-[11px]"
            >
              Close
            </Button>
          </form>
        )}
      </div>
    </div>
  );
}
