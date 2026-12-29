"use client";

import React, { useId, useMemo, useState } from "react";
import { useForm, type FieldErrors } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { z } from "@/lib/zod";
import { UploadCloud } from "lucide-react";
import type { PolicyDocumentItem } from "@agentic-hr/contracts";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { ErrorSummary, type ErrorSummaryItem } from "@/components/ui/error-summary";
import { FileField } from "@/components/ui/file-field";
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
import { useUploadPolicy } from "@/hooks/use-policies";
import { formatApiErrorMessage } from "@/lib/api-errors";
import { isAbortError, isOfflineError } from "@/lib/api-request";
import { mapErrorToForm } from "@/lib/form-utils";
import { countCodePoints } from "@/lib/limits";
import { POLICY_UPLOAD_RULES } from "@/lib/upload-validation";
import { useToastStore } from "@/stores/toast-store";

interface PolicyUploadFormProps {
  canManage: boolean;
  isOffline?: boolean;
  onUploaded?: (doc: PolicyDocumentItem) => void;
}

const policyUploadSchema = z.object({
  title: z
    .string()
    .trim()
    .refine((v) => countCodePoints(v) <= 255, "Title must be at most 255 characters."),
  doc_type: z.enum(["company_policy", "labour_law", "helpdesk_knowledge"]),
  visibility: z.enum(["all", "managers", "hr_only"]),
  language: z.enum(["auto", "en", "ur", "mixed"]),
  effective_date: z
    .string()
    .refine((v) => v === "" || /^\d{4}-\d{2}-\d{2}$/.test(v), "Enter a valid YYYY-MM-DD date."),
  source: z
    .string()
    .trim()
    .refine((v) => countCodePoints(v) <= 64, "Source must be at most 64 characters."),
});

type PolicyUploadFormValues = z.infer<typeof policyUploadSchema>;

const FIELD_NAMES: readonly (keyof PolicyUploadFormValues)[] = [
  "title",
  "doc_type",
  "visibility",
  "language",
  "effective_date",
  "source",
];

const FIELD_LABELS: Record<keyof PolicyUploadFormValues, string> = {
  title: "Policy Title (Optional)",
  doc_type: "Document Type",
  visibility: "Visibility",
  language: "Language",
  effective_date: "Effective Date (Optional)",
  source: "Source",
};

export function PolicyUploadForm({
  canManage,
  isOffline = false,
  onUploaded,
}: PolicyUploadFormProps) {
  const headingId = useId();
  const fileInputId = useId();
  const uploadPolicy = useUploadPolicy();
  const pushToast = useToastStore((s) => s.pushToast);

  const [selectedFile, setSelectedFile] = useState<File | null>(null);
  const [fileError, setFileError] = useState<string | null>(null);
  const [fileFieldKey, setFileFieldKey] = useState(0);
  const [serverErrors, setServerErrors] = useState<string[]>([]);
  const [submitAttempt, setSubmitAttempt] = useState(0);

  const form = useForm<PolicyUploadFormValues>({
    resolver: zodResolver(policyUploadSchema),
    shouldFocusError: false,
    defaultValues: {
      title: "",
      doc_type: "company_policy",
      visibility: "all",
      language: "auto",
      effective_date: "",
      source: "upload",
    },
  });

  const summaryItems: ErrorSummaryItem[] = useMemo(() => {
    const items: ErrorSummaryItem[] = [];
    for (const key of FIELD_NAMES) {
      const err = form.formState.errors[key];
      if (!err?.message) continue;
      const el = document.querySelector<HTMLElement>(
        `[data-policy-upload-form="true"] [name="${key}"]`
      );
      items.push({
        fieldId: el?.id || undefined,
        label: FIELD_LABELS[key],
        message: String(err.message),
      });
    }
    if (fileError) {
      items.push({
        fieldId: fileInputId,
        label: "Document File",
        message: fileError,
      });
    }
    for (const msg of serverErrors) {
      items.push({ message: msg });
    }
    return items;
  }, [form.formState.errors, fileError, serverErrors, fileInputId]);

  const handleInvalid = (_errors: FieldErrors<PolicyUploadFormValues>) => {
    if (!selectedFile && !fileError) {
      setFileError("Please select a policy document (PDF, DOCX, or TXT).");
    }
    setSubmitAttempt((c) => c + 1);
  };

  const handleSubmit = async (values: PolicyUploadFormValues) => {
    if (!canManage) return;
    if (!selectedFile) {
      setFileError(fileError || "Please select a policy document (PDF, DOCX, or TXT).");
      setSubmitAttempt((c) => c + 1);
      return;
    }

    setServerErrors([]);
    try {
      const uploaded = await uploadPolicy.mutateAsync({
        file: selectedFile,
        title: values.title || undefined,
        docType: values.doc_type,
        visibility: values.visibility,
        language: values.language === "auto" ? undefined : values.language,
        effectiveDate: values.effective_date || undefined,
        source: values.source || "upload",
      });

      form.reset({
        title: "",
        doc_type: "company_policy",
        visibility: "all",
        language: "auto",
        effective_date: "",
        source: "upload",
      });
      setSelectedFile(null);
      setFileError(null);
      setFileFieldKey((k) => k + 1);

      pushToast({
        variant: "success",
        title: "Policy uploaded",
        description: `'${uploaded.title}' (v${uploaded.version ?? 1}) — ${uploaded.ingestion_status}.`,
      });
      onUploaded?.(uploaded);
    } catch (err: unknown) {
      if (isAbortError(err)) return;
      if (isOfflineError(err)) {
        const offlineMsg = "FastAPI backend is offline; policy upload cannot proceed.";
        setServerErrors([offlineMsg]);
        setSubmitAttempt((c) => c + 1);
        pushToast({ variant: "error", title: "Policy upload failed", description: offlineMsg });
        return;
      }
      const mapped = mapErrorToForm(err, FIELD_NAMES, "Failed to upload policy document.");
      for (const [field, msg] of Object.entries(mapped.fieldErrors)) {
        form.setError(field as keyof PolicyUploadFormValues, { message: msg });
      }
      const message = formatApiErrorMessage(err, "Failed to upload policy document.");
      setServerErrors(mapped.formErrors.length > 0 ? [message] : [message]);
      setSubmitAttempt((c) => c + 1);
      pushToast({ variant: "error", title: "Policy upload failed", description: message });
    }
  };

  return (
    <Card className="border border-border bg-card shadow-sm">
      <CardHeader>
        <div className="flex items-center gap-2">
          <UploadCloud className="h-4 w-4 text-primary" aria-hidden="true" />
          <CardTitle id={headingId} className="text-sm font-bold text-foreground">
            Upload Policy Document
          </CardTitle>
        </div>
        <CardDescription className="text-xs">
          PDF, DOCX, or UTF-8 TXT (max 10MB). New uploads with an existing title create draft v2+.
        </CardDescription>
      </CardHeader>
      <CardContent>
        {canManage ? (
          <Form {...form}>
            <form
              aria-labelledby={headingId}
              data-policy-upload-form="true"
              onSubmit={form.handleSubmit(handleSubmit, handleInvalid)}
              noValidate
              className="space-y-3 text-xs"
            >
              <ErrorSummary items={summaryItems} submitAttempt={submitAttempt} />

              <FormField
                control={form.control}
                name="title"
                render={({ field }) => (
                  <FormItem>
                    <FormLabel>Policy Title (Optional)</FormLabel>
                    <FormControl>
                      <Input
                        {...field}
                        type="text"
                        placeholder="e.g., 2026 Leave & Attendance Handbook"
                        className="h-9 bg-card text-xs"
                      />
                    </FormControl>
                    <FormMessage />
                  </FormItem>
                )}
              />

              <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                <FormField
                  control={form.control}
                  name="doc_type"
                  render={({ field }) => (
                    <FormItem>
                      <FormLabel>Document Type</FormLabel>
                      <FormControl>
                        <Select {...field} className="h-9 bg-card text-xs">
                          <option value="company_policy">Company Policy</option>
                          <option value="labour_law">Labour Law</option>
                          <option value="helpdesk_knowledge">Helpdesk Knowledge</option>
                        </Select>
                      </FormControl>
                      <FormMessage />
                    </FormItem>
                  )}
                />

                <FormField
                  control={form.control}
                  name="visibility"
                  render={({ field }) => (
                    <FormItem>
                      <FormLabel>Visibility</FormLabel>
                      <FormControl>
                        <Select {...field} className="h-9 bg-card text-xs">
                          <option value="all">All Employees</option>
                          <option value="managers">Managers+</option>
                          <option value="hr_only">HR Only</option>
                        </Select>
                      </FormControl>
                      <FormMessage />
                    </FormItem>
                  )}
                />
              </div>

              <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                <FormField
                  control={form.control}
                  name="language"
                  render={({ field }) => (
                    <FormItem>
                      <FormLabel>Language</FormLabel>
                      <FormControl>
                        <Select {...field} className="h-9 bg-card text-xs">
                          <option value="auto">Auto-detect (EN / UR)</option>
                          <option value="en">English (en)</option>
                          <option value="ur">Urdu (ur)</option>
                          <option value="mixed">Bilingual (mixed)</option>
                        </Select>
                      </FormControl>
                      <FormMessage />
                    </FormItem>
                  )}
                />

                <FormField
                  control={form.control}
                  name="effective_date"
                  render={({ field }) => (
                    <FormItem>
                      <FormLabel>Effective Date (Optional)</FormLabel>
                      <FormControl>
                        <Input {...field} type="date" className="h-9 bg-card text-xs" />
                      </FormControl>
                      <FormMessage />
                    </FormItem>
                  )}
                />
              </div>

              <FormField
                control={form.control}
                name="source"
                render={({ field }) => (
                  <FormItem>
                    <FormLabel>Source</FormLabel>
                    <FormControl>
                      <Input
                        {...field}
                        type="text"
                        placeholder="upload"
                        className="h-9 bg-card text-xs"
                      />
                    </FormControl>
                    <FormMessage />
                  </FormItem>
                )}
              />

              <FileField
                key={fileFieldKey}
                id={fileInputId}
                name="file"
                label="Document File"
                buttonLabel="Select Policy File"
                dropzoneTitle="Upload Policy File"
                dropzoneSubtitle="Drag & drop PDF, DOCX, or TXT (max 10 MB)"
                variant="dropzone"
                required
                rules={POLICY_UPLOAD_RULES}
                file={selectedFile}
                error={fileError}
                onFileChange={setSelectedFile}
                onErrorChange={setFileError}
                disabled={uploadPolicy.isPending || isOffline}
              />

              <Button
                type="submit"
                disabled={uploadPolicy.isPending || isOffline}
                className="w-full bg-primary text-primary-foreground hover:bg-primary-hover text-xs inline-flex items-center justify-center gap-1.5"
              >
                <UploadCloud className="h-3.5 w-3.5" aria-hidden="true" />
                {uploadPolicy.isPending ? "Uploading Policy..." : "Upload Policy"}
              </Button>
            </form>
          </Form>
        ) : (
          <p className="text-xs text-muted-foreground">
            Uploading, editing, or publishing corporate policy documents requires Owner or HR Head
            privileges.
          </p>
        )}
      </CardContent>
    </Card>
  );
}
