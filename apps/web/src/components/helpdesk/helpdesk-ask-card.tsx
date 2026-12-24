"use client";

import React, { useState } from "react";
import { Bot, SendHorizontal, ShieldAlert, Ticket as TicketIcon, XCircle } from "lucide-react";
import type { HelpdeskAskResponse } from "@agentic-hr/contracts";
import { CitationChips } from "@/components/chat/citation-chips";
import {
  TicketCategoryBadge,
  TicketPriorityBadge,
} from "@/components/helpdesk/ticket-status-badges";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { CharacterCounter } from "@/components/ui/character-counter";
import { Field, FieldControl, FieldError, FieldLabel } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { LangText } from "@/components/ui/lang-text";
import { useAskHelpdesk } from "@/hooks/use-tickets";
import { isOfflineError } from "@/lib/api-request";
import {
  countCodePoints,
  MAX_HELPDESK_QUESTION_CHARS,
  MIN_HELPDESK_QUESTION_CHARS,
} from "@/lib/limits";

const HELPDESK_QUICK_PROMPTS: Array<{ label: string; question: string }> = [
  {
    label: "VPN & SSO Reset Guide",
    question: "How do I reset my corporate VPN password?",
  },
  {
    label: "IT Equipment Request",
    question: "My laptop charger stopped working and needs replacement",
  },
];

interface HelpdeskAskCardProps {
  isOffline: boolean;
  onOpenTicket: (ticketId: string) => void;
}

export function HelpdeskAskCard({ isOffline, onOpenTicket }: HelpdeskAskCardProps) {
  const askMutation = useAskHelpdesk();
  const [question, setQuestion] = useState("");
  const [lastResult, setLastResult] = useState<HelpdeskAskResponse | null>(null);
  const [liveHttpError, setLiveHttpError] = useState<string | null>(null);

  const questionChars = countCodePoints(question);
  const isOverLimit = questionChars > MAX_HELPDESK_QUESTION_CHARS;
  const questionError = isOverLimit
    ? `Question exceeds the ${MAX_HELPDESK_QUESTION_CHARS.toLocaleString("en-US")}-character limit.`
    : null;

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    const clean = question.trim();
    if (
      countCodePoints(clean) < MIN_HELPDESK_QUESTION_CHARS ||
      isOverLimit ||
      askMutation.isPending ||
      isOffline
    ) {
      return;
    }

    setLiveHttpError(null);
    try {
      const res = await askMutation.mutateAsync({ question: clean });
      setLastResult(res);
    } catch (err: unknown) {
      if (!isOfflineError(err)) {
        setLiveHttpError(
          err instanceof Error ? err.message : "Failed to reach Helpdesk assistant."
        );
      }
    }
  };

  return (
    <Card className="border border-border bg-card shadow-sm">
      <CardHeader className="pb-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <Bot className="h-5 w-5 text-primary" aria-hidden="true" />
            <div>
              <CardTitle className="text-base text-foreground">
                Ask Helpdesk Knowledge Base
              </CardTitle>
              <CardDescription className="text-xs">
                Get instant IT, Facilities, or HR KB answers with verified citations—or auto-route
                unmatched issues to a Helpdesk ticket.
              </CardDescription>
            </div>
          </div>
        </div>
      </CardHeader>

      <CardContent className="space-y-3">
        <div className="flex flex-wrap gap-1.5">
          {HELPDESK_QUICK_PROMPTS.map((item) => (
            <button
              key={item.label}
              type="button"
              disabled={askMutation.isPending || isOffline}
              onClick={() => setQuestion(item.question)}
              className="rounded-full border border-border bg-background px-2.5 py-1 text-[11px] font-medium text-foreground hover:border-primary hover:text-primary transition-colors disabled:opacity-50"
            >
              {item.label}
            </button>
          ))}
        </div>

        <form
          noValidate
          onSubmit={handleSubmit}
          className="flex flex-col sm:flex-row gap-2 items-start"
        >
          <Field className="flex-1 w-full min-w-0 gap-1">
            <FieldLabel className="sr-only">Ask Helpdesk a question</FieldLabel>
            <FieldControl>
              <Input
                type="text"
                dir="auto"
                placeholder="Ask IT/HR support in English, اردو, or Roman Urdu..."
                value={question}
                onChange={(e) => setQuestion(e.target.value)}
                disabled={isOffline}
                className="bg-card text-xs"
              />
            </FieldControl>
            <div className="flex items-start justify-between gap-2">
              <div className="min-w-0 flex-1">
                <FieldError announce="assertive">{questionError}</FieldError>
              </div>
              <CharacterCounter current={questionChars} max={MAX_HELPDESK_QUESTION_CHARS} />
            </div>
          </Field>
          <Button
            type="submit"
            disabled={
              isOffline ||
              askMutation.isPending ||
              isOverLimit ||
              countCodePoints(question.trim()) < MIN_HELPDESK_QUESTION_CHARS
            }
            className="bg-primary text-primary-foreground hover:bg-primary-hover text-xs inline-flex items-center gap-1.5 shrink-0"
          >
            <SendHorizontal className="h-3.5 w-3.5" aria-hidden="true" />
            {askMutation.isPending ? "Checking KB..." : "Ask Helpdesk"}
          </Button>
        </form>

        {liveHttpError && (
          <div
            role="alert"
            className="flex items-center gap-2 rounded-small border border-destructive/30 bg-destructive/10 px-3 py-2 text-xs text-destructive"
          >
            <XCircle className="h-4 w-4 text-destructive shrink-0" aria-hidden="true" />
            <span>{liveHttpError}</span>
          </div>
        )}

        {lastResult && (
          <div className="rounded-medium border border-border bg-background p-3.5 space-y-2.5">
            {lastResult.answered ? (
              <>
                <p
                  dir="auto"
                  className="text-xs leading-relaxed text-foreground whitespace-pre-wrap"
                >
                  {lastResult.answer}
                </p>
                <CitationChips citations={lastResult.citations} />
              </>
            ) : (
              <div className="space-y-2.5">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex flex-wrap items-center gap-2">
                    {lastResult.privileged_request_blocked ? (
                      <ShieldAlert className="h-4 w-4 text-warning" aria-hidden="true" />
                    ) : (
                      <TicketIcon className="h-4 w-4 text-primary" aria-hidden="true" />
                    )}
                    <span className="text-xs font-bold text-foreground">
                      Ticket Created: {lastResult.ticket_number || lastResult.ticket?.ticket_number}
                    </span>
                    {lastResult.category && <TicketCategoryBadge category={lastResult.category} />}
                    {lastResult.priority && <TicketPriorityBadge priority={lastResult.priority} />}
                  </div>

                  {lastResult.ticket?.id && (
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      onClick={() => onOpenTicket(lastResult.ticket!.id)}
                      className="h-7 px-2.5 text-[11px] border-primary text-primary hover:bg-info/10"
                    >
                      Open Ticket Detail
                    </Button>
                  )}
                </div>

                <LangText as="p" className="text-xs text-muted-foreground leading-relaxed">
                  {lastResult.answer}
                </LangText>
              </div>
            )}
          </div>
        )}
      </CardContent>
    </Card>
  );
}
