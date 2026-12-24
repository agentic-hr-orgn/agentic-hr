"use client";

import React from "react";
import { SendHorizontal, Square } from "lucide-react";
import { Button } from "@/components/ui/button";
import { CharacterCounter } from "@/components/ui/character-counter";
import { Field, FieldControl, FieldError, FieldLabel } from "@/components/ui/field";
import { LangText } from "@/components/ui/lang-text";
import { Textarea } from "@/components/ui/textarea";
import { countCodePoints, MAX_CHAT_MESSAGE_CHARS } from "@/lib/limits";

const STARTER_PROMPTS: Array<{ label: string; prompt: string }> = [
  {
    label: "Annual Leave Policy",
    prompt: "How many paid annual leave days do full-time employees receive per year?",
  },
  {
    label: "My Leave Balance",
    prompt: "What is my leave balance for this year?",
  },
  {
    label: "Request Leave",
    prompt: "I want to apply for annual leave next Monday",
  },
  {
    label: "بیماری کی چھٹی (Urdu)",
    prompt: "بیماری کی کتنی چھٹیاں ملتی ہیں اور میڈیکل سرٹیفکیٹ کب ضروری ہے؟",
  },
];

interface ChatComposerProps {
  value: string;
  onChange: (value: string) => void;
  onSend: () => void;
  onAbort?: () => void;
  isStreaming: boolean;
  isBusy: boolean;
  isOffline: boolean;
}

export function ChatComposer({
  value,
  onChange,
  onSend,
  onAbort,
  isStreaming,
  isBusy,
  isOffline,
}: ChatComposerProps) {
  const charCount = countCodePoints(value);
  const isOverLimit = charCount > MAX_CHAT_MESSAGE_CHARS;
  const limitError = isOverLimit
    ? `Message exceeds the ${MAX_CHAT_MESSAGE_CHARS.toLocaleString("en-US")}-character limit (${charCount.toLocaleString("en-US")} entered).`
    : null;
  const canSend = !isStreaming && !isBusy && !isOffline && !isOverLimit && value.trim().length > 0;

  const handleKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
      e.preventDefault();
      if (canSend) {
        onSend();
      }
    }
  };

  return (
    <div className="border-t border-border bg-background p-3.5 space-y-2.5">
      <div className="flex flex-wrap gap-1.5">
        {STARTER_PROMPTS.map((item) => (
          <button
            key={item.label}
            type="button"
            disabled={isStreaming || isOffline}
            onClick={() => onChange(item.prompt)}
            className="rounded-full border border-border bg-card px-2.5 py-1 text-[11px] font-medium text-foreground hover:border-primary hover:text-primary transition-colors disabled:opacity-50"
          >
            <LangText>{item.label}</LangText>
          </button>
        ))}
      </div>

      <form
        noValidate
        onSubmit={(e) => {
          e.preventDefault();
          if (canSend) onSend();
        }}
        className="flex flex-col sm:flex-row gap-2 items-stretch sm:items-end"
      >
        <Field className="flex-1 min-w-0">
          <FieldLabel className="sr-only">Ask Policy Brain a question</FieldLabel>
          <FieldControl>
            <Textarea
              dir="auto"
              rows={2}
              placeholder="Ask about HR policies in English, اردو, or Roman Urdu... (Enter to send, Shift+Enter for newline)"
              value={value}
              onChange={(e) => onChange(e.target.value)}
              onKeyDown={handleKeyDown}
              disabled={isOffline}
              className="min-h-[60px] resize-none bg-card text-xs"
            />
          </FieldControl>
          <div className="flex items-start justify-between gap-2">
            <div className="min-w-0 flex-1">
              <FieldError announce="assertive">{limitError}</FieldError>
            </div>
            <CharacterCounter current={charCount} max={MAX_CHAT_MESSAGE_CHARS} />
          </div>
        </Field>

        {isStreaming ? (
          <Button
            type="button"
            onClick={onAbort}
            variant="outline"
            className="h-10 px-4 text-xs border-destructive/30 text-destructive hover:bg-destructive/10 inline-flex items-center gap-1.5 shrink-0 sm:mb-6"
          >
            <Square className="h-3.5 w-3.5" aria-hidden="true" />
            Stop
          </Button>
        ) : (
          <Button
            type="submit"
            disabled={!canSend}
            className="h-10 px-4 text-xs bg-primary text-primary-foreground hover:bg-primary-hover inline-flex items-center gap-1.5 shrink-0 sm:mb-6"
          >
            <SendHorizontal className="h-3.5 w-3.5" aria-hidden="true" />
            Send
          </Button>
        )}
      </form>
    </div>
  );
}
