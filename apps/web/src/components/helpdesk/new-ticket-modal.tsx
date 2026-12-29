"use client";

import React, { useMemo, useRef, useState } from "react";
import { PlusCircle } from "lucide-react";
import { useForm, useWatch, type FieldErrors } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { z } from "@/lib/zod";
import type { TicketCategory, TicketPriority } from "@agentic-hr/contracts";
import {
  CATEGORY_LABELS,
  PRIORITY_LABELS,
  TICKET_CATEGORIES,
  TICKET_PRIORITIES,
} from "@/components/helpdesk/ticket-status-badges";
import { Button } from "@/components/ui/button";
import { CharacterCounter } from "@/components/ui/character-counter";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { ErrorSummary, type ErrorSummaryItem } from "@/components/ui/error-summary";
import {
  Form,
  FormControl,
  FormField,
  FormItem,
  FormLabel,
  FormMessage,
} from "@/components/ui/form";
import { Input } from "@/components/ui/input";
import { Select } from "@/components/ui/select";
import { Textarea } from "@/components/ui/textarea";
import { useCreateTicket } from "@/hooks/use-tickets";
import { isOfflineError } from "@/lib/api-request";
import { mapErrorToForm, useReturnFocus } from "@/lib/form-utils";
import {
  MAX_TICKET_DESCRIPTION_CHARS,
  MAX_TICKET_SUBJECT_CHARS,
  MIN_TICKET_DESCRIPTION_CHARS,
  MIN_TICKET_SUBJECT_CHARS,
  countCodePoints,
} from "@/lib/limits";
import { useToastStore } from "@/stores/toast-store";

interface NewTicketModalProps {
  isOpen: boolean;
  isOffline: boolean;
  onClose: () => void;
  onCreated: (ticketId: string) => void;
}

const newTicketSchema = z.object({
  category: z.enum(TICKET_CATEGORIES),
  priority: z.enum(TICKET_PRIORITIES),
  subject: z
    .string()
    .trim()
    .refine(
      (v) => countCodePoints(v) >= MIN_TICKET_SUBJECT_CHARS,
      `Subject must be at least ${MIN_TICKET_SUBJECT_CHARS} characters.`
    )
    .refine(
      (v) => countCodePoints(v) <= MAX_TICKET_SUBJECT_CHARS,
      `Subject must be at most ${MAX_TICKET_SUBJECT_CHARS} characters.`
    ),
  description: z
    .string()
    .trim()
    .refine(
      (v) => countCodePoints(v) >= MIN_TICKET_DESCRIPTION_CHARS,
      `Description must be at least ${MIN_TICKET_DESCRIPTION_CHARS} characters.`
    )
    .refine(
      (v) => countCodePoints(v) <= MAX_TICKET_DESCRIPTION_CHARS,
      `Description must be at most ${MAX_TICKET_DESCRIPTION_CHARS.toLocaleString("en-US")} characters.`
    ),
});

type NewTicketFormValues = {
  category: TicketCategory;
  priority: TicketPriority;
  subject: string;
  description: string;
};

const FIELD_NAMES: readonly (keyof NewTicketFormValues)[] = [
  "category",
  "priority",
  "subject",
  "description",
];

const FIELD_LABELS: Record<keyof NewTicketFormValues, string> = {
  category: "Category",
  priority: "Priority",
  subject: "Subject",
  description: "Description",
};

export function NewTicketModal({ isOpen, isOffline, onClose, onCreated }: NewTicketModalProps) {
  useReturnFocus(isOpen);

  const createTicket = useCreateTicket();
  const pushToast = useToastStore((s) => s.pushToast);
  const firstSelectRef = useRef<HTMLSelectElement | null>(null);
  const [serverErrors, setServerErrors] = useState<string[]>([]);
  const [submitAttempt, setSubmitAttempt] = useState(0);

  const form = useForm<NewTicketFormValues>({
    resolver: zodResolver(newTicketSchema),
    shouldFocusError: false,
    defaultValues: {
      category: "hr_policy",
      priority: "medium",
      subject: "",
      description: "",
    },
  });

  const isSubmitting = createTicket.isPending || form.formState.isSubmitting;
  const subjectValue = useWatch({ control: form.control, name: "subject" });
  const descValue = useWatch({ control: form.control, name: "description" });

  const summaryItems: ErrorSummaryItem[] = useMemo(() => {
    const items: ErrorSummaryItem[] = [];
    for (const key of FIELD_NAMES) {
      const err = form.formState.errors[key];
      if (!err?.message) continue;
      const el = document.querySelector<HTMLElement>(`[name="${key}"]`);
      items.push({
        fieldId: el?.id || undefined,
        label: FIELD_LABELS[key],
        message: String(err.message),
      });
    }
    for (const msg of serverErrors) {
      items.push({ message: msg });
    }
    return items;
  }, [form.formState.errors, serverErrors]);

  const handleInvalid = (_errors: FieldErrors<NewTicketFormValues>) => {
    setSubmitAttempt((c) => c + 1);
  };

  const handleValidSubmit = async (values: NewTicketFormValues) => {
    if (isOffline) return;
    setServerErrors([]);

    try {
      const created = await createTicket.mutateAsync({
        category: values.category,
        priority: values.priority,
        subject: values.subject.trim(),
        description: values.description.trim(),
        source: "manual",
      });
      pushToast({
        variant: "success",
        title: `Ticket Created (${created.ticket_number})`,
        description: `Routed to ${CATEGORY_LABELS[created.category]} support.`,
      });
      form.reset();
      onCreated(created.id);
      onClose();
    } catch (err: unknown) {
      if (isOfflineError(err)) {
        setServerErrors(["FastAPI backend is offline; ticket could not be created."]);
      } else {
        const mapped = mapErrorToForm(err, FIELD_NAMES, "Failed to create ticket.");
        for (const [field, message] of Object.entries(mapped.fieldErrors)) {
          if (message) {
            form.setError(field as keyof NewTicketFormValues, { message });
          }
        }
        setServerErrors(mapped.formErrors);
      }
      setSubmitAttempt((c) => c + 1);
    }
  };

  return (
    <Dialog
      open={isOpen}
      onOpenChange={(nextOpen) => {
        if (!nextOpen && !isSubmitting) {
          onClose();
        }
      }}
    >
      <DialogContent
        closeLabel="Close modal"
        closeDisabled={isSubmitting}
        onOpenAutoFocus={(e) => {
          if (firstSelectRef.current) {
            e.preventDefault();
            firstSelectRef.current.focus();
          }
        }}
        onEscapeKeyDown={(e) => {
          if (isSubmitting) e.preventDefault();
        }}
        onInteractOutside={(e) => {
          if (isSubmitting || form.formState.isDirty) e.preventDefault();
        }}
        className="max-w-lg p-0 gap-0"
      >
        <DialogHeader className="border-b border-border bg-background px-5 py-3.5">
          <DialogTitle className="text-sm font-bold flex items-center gap-2">
            <PlusCircle className="h-4 w-4 text-primary" aria-hidden="true" />
            Create Support Ticket
          </DialogTitle>
          <DialogDescription className="text-[11px]">
            Submit an HR, IT, or Facilities request with automatic SLA tracking and routing.
          </DialogDescription>
        </DialogHeader>

        <Form {...form}>
          <form
            noValidate
            onSubmit={form.handleSubmit(handleValidSubmit, handleInvalid)}
            className="p-5 space-y-4 text-xs"
          >
            <ErrorSummary items={summaryItems} submitAttempt={submitAttempt} />

            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
              <FormField
                control={form.control}
                name="category"
                render={({ field }) => (
                  <FormItem>
                    <FormLabel>Category</FormLabel>
                    <FormControl>
                      <Select
                        {...field}
                        ref={(el) => {
                          field.ref(el);
                          firstSelectRef.current = el;
                        }}
                      >
                        {TICKET_CATEGORIES.map((cat) => (
                          <option key={cat} value={cat}>
                            {CATEGORY_LABELS[cat]}
                          </option>
                        ))}
                      </Select>
                    </FormControl>
                    <FormMessage />
                  </FormItem>
                )}
              />

              <FormField
                control={form.control}
                name="priority"
                render={({ field }) => (
                  <FormItem>
                    <FormLabel>Priority</FormLabel>
                    <FormControl>
                      <Select {...field}>
                        {TICKET_PRIORITIES.map((pri) => (
                          <option key={pri} value={pri}>
                            {PRIORITY_LABELS[pri]}
                          </option>
                        ))}
                      </Select>
                    </FormControl>
                    <FormMessage />
                  </FormItem>
                )}
              />
            </div>

            <FormField
              control={form.control}
              name="subject"
              render={({ field }) => (
                <FormItem>
                  <div className="flex items-center justify-between gap-2">
                    <FormLabel required>Subject</FormLabel>
                    <CharacterCounter
                      current={countCodePoints(subjectValue)}
                      max={MAX_TICKET_SUBJECT_CHARS}
                    />
                  </div>
                  <FormControl>
                    <Input
                      {...field}
                      type="text"
                      dir="auto"
                      required
                      placeholder="Brief summary of your issue..."
                    />
                  </FormControl>
                  <FormMessage />
                </FormItem>
              )}
            />

            <FormField
              control={form.control}
              name="description"
              render={({ field }) => (
                <FormItem>
                  <div className="flex items-center justify-between gap-2">
                    <FormLabel required>Description</FormLabel>
                    <CharacterCounter
                      current={countCodePoints(descValue)}
                      max={MAX_TICKET_DESCRIPTION_CHARS}
                    />
                  </div>
                  <FormControl>
                    <Textarea
                      {...field}
                      dir="auto"
                      rows={4}
                      required
                      placeholder="Provide full context so our HR/IT team can resolve this quickly..."
                    />
                  </FormControl>
                  <FormMessage />
                </FormItem>
              )}
            />

            <DialogFooter className="border-t border-border pt-3">
              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={onClose}
                disabled={isSubmitting}
                className="text-xs"
              >
                Cancel
              </Button>
              <Button
                type="submit"
                size="sm"
                disabled={isSubmitting || isOffline}
                className="bg-primary text-primary-foreground hover:bg-primary-hover text-xs"
              >
                {isSubmitting ? "Submitting..." : "Submit Ticket"}
              </Button>
            </DialogFooter>
          </form>
        </Form>
      </DialogContent>
    </Dialog>
  );
}
