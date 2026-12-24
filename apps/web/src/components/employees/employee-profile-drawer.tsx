"use client";

import React, { useId, useMemo, useRef, useState } from "react";
import { useForm, type FieldErrors } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { z } from "zod";
import {
  CheckCircle2,
  Download,
  Edit3,
  Eye,
  EyeOff,
  FileText,
  Lock,
  ShieldCheck,
  Trash2,
  UploadCloud,
  XCircle,
} from "lucide-react";
import type { Department, EmployeeSummary, EmployeeUpdateRequest } from "@agentic-hr/contracts";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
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
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet";
import { useCurrentUser } from "@/hooks/use-current-user";
import {
  useDeleteEmployeeDocument,
  useDownloadEmployeeDocument,
  useEmployeeDocuments,
  useEmployeeProfile,
  useUpdateEmployee,
  useUploadEmployeeDocument,
} from "@/hooks/use-employees";
import { LangText } from "@/components/ui/lang-text";
import { useFormatters } from "@/hooks/use-formatters";
import { isOfflineError } from "@/lib/api-request";
import { mapErrorToForm, useReturnFocus } from "@/lib/form-utils";
import {
  countCodePoints,
  MAX_EMPLOYEE_BANK_CHARS,
  MAX_EMPLOYEE_CNIC_CHARS,
  MAX_EMPLOYEE_JOB_TITLE_CHARS,
  MAX_EMPLOYEE_NAME_CHARS,
  MAX_EMPLOYEE_PHONE_CHARS,
} from "@/lib/limits";
import { EMPLOYEE_DOCUMENT_RULES } from "@/lib/upload-validation";
import { useToastStore } from "@/stores/toast-store";

interface EmployeeProfileDrawerProps {
  employeeId: string | null;
  onClose: () => void;
  departments: Department[];
  managerOptions: EmployeeSummary[];
}

interface DrawerInnerProps {
  employeeId: string;
  onClose: () => void;
  departments: Department[];
  managerOptions: EmployeeSummary[];
}

const editProfileSchema = z.object({
  full_name: z
    .string()
    .trim()
    .min(1, "Full name is required.")
    .refine(
      (v) => countCodePoints(v) <= MAX_EMPLOYEE_NAME_CHARS,
      `Full name must be at most ${MAX_EMPLOYEE_NAME_CHARS} characters.`
    ),
  phone: z
    .string()
    .trim()
    .refine(
      (v) => countCodePoints(v) <= MAX_EMPLOYEE_PHONE_CHARS,
      `Phone must be at most ${MAX_EMPLOYEE_PHONE_CHARS} characters.`
    ),
  job_title: z
    .string()
    .trim()
    .min(1, "Job title is required.")
    .refine(
      (v) => countCodePoints(v) <= MAX_EMPLOYEE_JOB_TITLE_CHARS,
      `Job title must be at most ${MAX_EMPLOYEE_JOB_TITLE_CHARS} characters.`
    ),
  department_id: z.string(),
  manager_id: z.string(),
  employment_type: z.enum(["full_time", "part_time", "contract", "intern"]),
  status: z.enum(["active", "invited", "on_leave", "terminated", "resigned"]),
  cnic: z
    .string()
    .trim()
    .refine(
      (v) => countCodePoints(v) <= MAX_EMPLOYEE_CNIC_CHARS,
      `CNIC must be at most ${MAX_EMPLOYEE_CNIC_CHARS} characters.`
    ),
  bank_account: z
    .string()
    .trim()
    .refine(
      (v) => countCodePoints(v) <= MAX_EMPLOYEE_BANK_CHARS,
      `Bank account / IBAN must be at most ${MAX_EMPLOYEE_BANK_CHARS} characters.`
    ),
});

type EditProfileFormValues = z.infer<typeof editProfileSchema>;

const EDIT_FIELD_NAMES: readonly (keyof EditProfileFormValues)[] = [
  "full_name",
  "phone",
  "job_title",
  "department_id",
  "manager_id",
  "employment_type",
  "status",
  "cnic",
  "bank_account",
];

const EDIT_FIELD_LABELS: Record<keyof EditProfileFormValues, string> = {
  full_name: "Full Name",
  phone: "Phone",
  job_title: "Job Title",
  department_id: "Department",
  manager_id: "Manager",
  employment_type: "Employment Type",
  status: "Status",
  cnic: "Update CNIC",
  bank_account: "Update Bank Account / IBAN",
};

const uploadDocSchema = z.object({
  document_type: z.enum(["cnic", "contract", "certificate", "other"]),
  title: z
    .string()
    .trim()
    .refine((v) => countCodePoints(v) <= 200, "Title must be at most 200 characters."),
  expiry_date: z
    .string()
    .refine((v) => v === "" || /^\d{4}-\d{2}-\d{2}$/.test(v), "Enter a valid YYYY-MM-DD date."),
});

type UploadDocFormValues = z.infer<typeof uploadDocSchema>;

const DOC_FIELD_NAMES: readonly (keyof UploadDocFormValues)[] = [
  "document_type",
  "title",
  "expiry_date",
];

const DOC_FIELD_LABELS: Record<keyof UploadDocFormValues, string> = {
  document_type: "Document Type",
  title: "Title (Optional)",
  expiry_date: "Expiry Date (Optional)",
};

function getExpiryBadgeProps(
  expiryDateIso: string | null | undefined,
  getDaysUntilFn: (iso: string | null | undefined) => number | null
): {
  label: string;
  className: string;
} | null {
  if (!expiryDateIso) return null;
  const days = getDaysUntilFn(expiryDateIso);
  if (days === null) {
    return {
      label: `Expires ${expiryDateIso}`,
      className: "border-border bg-muted text-muted-foreground",
    };
  }
  if (days < 0) {
    return {
      label: `Expired (${Math.abs(days)}d ago)`,
      className: "border-destructive/30 bg-destructive/10 text-destructive font-semibold",
    };
  }
  if (days <= 7) {
    return {
      label: days === 0 ? "Expires today" : `Expires in ${days}d`,
      className: "border-destructive/30 bg-destructive/10 text-destructive font-semibold",
    };
  }
  if (days <= 30) {
    return {
      label: `Expires in ${days}d`,
      className: "border-warning/30 bg-warning/10 text-warning font-semibold",
    };
  }
  return {
    label: `Expires ${expiryDateIso}`,
    className: "border-border bg-muted text-muted-foreground",
  };
}

function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

function EmployeeProfileDrawerContent({
  employeeId,
  onClose,
  departments,
  managerOptions,
}: DrawerInnerProps) {
  useReturnFocus(true);

  const contentRef = useRef<HTMLDivElement | null>(null);
  const docFileId = useId();
  const pushToast = useToastStore((s) => s.pushToast);

  const { formatDateTime, getDaysUntil } = useFormatters();
  const { data: currentUser } = useCurrentUser();
  const {
    data: profile,
    isLoading: isProfileLoading,
    error: profileError,
  } = useEmployeeProfile(employeeId);
  const updateEmployee = useUpdateEmployee();

  const {
    data: documents = [],
    isLoading: isDocsLoading,
    error: docsError,
  } = useEmployeeDocuments(employeeId);
  const uploadDoc = useUploadEmployeeDocument(employeeId);
  const downloadDoc = useDownloadEmployeeDocument();
  const deleteDoc = useDeleteEmployeeDocument(employeeId);

  const [activeTab, setActiveTab] = useState<"profile" | "documents">("profile");
  const [isRevealed, setIsRevealed] = useState(false);
  const [isEditing, setIsEditing] = useState(false);
  const [bannerError, setBannerError] = useState<string | null>(null);
  const [bannerSuccess, setBannerSuccess] = useState<string | null>(null);

  const [editServerErrors, setEditServerErrors] = useState<string[]>([]);
  const [editSubmitAttempt, setEditSubmitAttempt] = useState(0);

  const [selectedFile, setSelectedFile] = useState<File | null>(null);
  const [fileError, setFileError] = useState<string | null>(null);
  const [fileFieldKey, setFileFieldKey] = useState(0);
  const [docServerErrors, setDocServerErrors] = useState<string[]>([]);
  const [docSubmitAttempt, setDocSubmitAttempt] = useState(0);

  const editForm = useForm<EditProfileFormValues>({
    resolver: zodResolver(editProfileSchema),
    shouldFocusError: false,
    defaultValues: {
      full_name: "",
      phone: "",
      job_title: "",
      department_id: "",
      manager_id: "",
      employment_type: "full_time",
      status: "active",
      cnic: "",
      bank_account: "",
    },
  });

  const docForm = useForm<UploadDocFormValues>({
    resolver: zodResolver(uploadDocSchema),
    shouldFocusError: false,
    defaultValues: {
      document_type: "cnic",
      title: "",
      expiry_date: "",
    },
  });

  const isMutating =
    updateEmployee.isPending ||
    uploadDoc.isPending ||
    deleteDoc.isPending ||
    editForm.formState.isSubmitting ||
    docForm.formState.isSubmitting;

  const isDirty =
    (isEditing && editForm.formState.isDirty) || Boolean(selectedFile) || docForm.formState.isDirty;

  const userRole = currentUser?.role?.toLowerCase() || "employee";
  const canManageProfile =
    userRole === "owner" || userRole === "manager" || currentUser?.is_hr_head === true;
  const canDeleteDocs = userRole === "owner" || currentUser?.is_hr_head === true;

  const liveProfileError =
    profileError && !isOfflineError(profileError) ? profileError.message : null;
  const liveDocsError = docsError && !isOfflineError(docsError) ? docsError.message : null;
  const displayedError = bannerError || liveProfileError || liveDocsError;

  const editSummaryItems: ErrorSummaryItem[] = useMemo(() => {
    const items: ErrorSummaryItem[] = [];
    for (const key of EDIT_FIELD_NAMES) {
      const err = editForm.formState.errors[key];
      if (!err?.message) continue;
      const el = document.querySelector<HTMLElement>(
        `[data-edit-profile-form="true"] [name="${key}"]`
      );
      items.push({
        fieldId: el?.id || undefined,
        label: EDIT_FIELD_LABELS[key],
        message: String(err.message),
      });
    }
    for (const msg of editServerErrors) {
      items.push({ message: msg });
    }
    return items;
  }, [editForm.formState.errors, editServerErrors]);

  const docSummaryItems: ErrorSummaryItem[] = useMemo(() => {
    const items: ErrorSummaryItem[] = [];
    for (const key of DOC_FIELD_NAMES) {
      const err = docForm.formState.errors[key];
      if (!err?.message) continue;
      const el = document.querySelector<HTMLElement>(
        `[data-upload-doc-form="true"] [name="${key}"]`
      );
      items.push({
        fieldId: el?.id || undefined,
        label: DOC_FIELD_LABELS[key],
        message: String(err.message),
      });
    }
    if (fileError) {
      items.push({
        fieldId: docFileId,
        label: "Document File",
        message: fileError,
      });
    }
    for (const msg of docServerErrors) {
      items.push({ message: msg });
    }
    return items;
  }, [docForm.formState.errors, fileError, docServerErrors, docFileId]);

  const handleStartEdit = () => {
    if (!profile) return;
    setBannerError(null);
    setBannerSuccess(null);
    setEditServerErrors([]);
    editForm.reset({
      full_name: profile.full_name,
      phone: profile.phone ?? "",
      job_title: profile.job_title,
      department_id: profile.department_id ?? "",
      manager_id: profile.manager_id ?? "",
      employment_type:
        (profile.employment_type as "full_time" | "part_time" | "contract" | "intern") ||
        "full_time",
      status:
        (profile.status as "active" | "invited" | "on_leave" | "terminated" | "resigned") ||
        "active",
      cnic: profile.cnic ?? "",
      bank_account: profile.bank_account ?? "",
    });
    setIsEditing(true);
  };

  const handleEditInvalid = (_errors: FieldErrors<EditProfileFormValues>) => {
    setEditSubmitAttempt((c) => c + 1);
  };

  const handleSaveEdit = async (values: EditProfileFormValues) => {
    if (!profile) return;
    setBannerError(null);
    setBannerSuccess(null);
    setEditServerErrors([]);

    const payload: EmployeeUpdateRequest = {
      full_name: values.full_name,
      phone: values.phone ? values.phone : null,
      job_title: values.job_title,
      department_id: values.department_id || null,
      manager_id: values.manager_id || null,
      employment_type: values.employment_type,
      status: values.status,
    };

    // Only send PII keys when caller has edit rights AND explicitly edited non-empty values
    if (profile.can_edit_sensitive) {
      if (editForm.formState.dirtyFields.cnic && values.cnic) {
        payload.cnic = values.cnic;
      }
      if (editForm.formState.dirtyFields.bank_account && values.bank_account) {
        payload.bank_account = values.bank_account;
      }
    }

    try {
      await updateEmployee.mutateAsync({ employeeId: profile.id, payload });
      setIsEditing(false);
      setBannerSuccess("Employee profile updated in PostgreSQL & queued for Sheets sync.");
      pushToast({
        variant: "success",
        title: "Employee profile updated",
        description: `${profile.full_name} saved in PostgreSQL & queued for Sheets sync.`,
      });
    } catch (err: unknown) {
      const mapped = mapErrorToForm(err, EDIT_FIELD_NAMES, "Failed to update employee profile.");
      for (const [field, msg] of Object.entries(mapped.fieldErrors)) {
        editForm.setError(field as keyof EditProfileFormValues, { message: msg });
      }
      if (mapped.formErrors.length > 0) {
        setEditServerErrors(mapped.formErrors);
      }
      setEditSubmitAttempt((c) => c + 1);
      const msg = err instanceof Error ? err.message : "Failed to update employee profile.";
      pushToast({ variant: "error", title: "Profile update failed", description: msg });
    }
  };

  const handleDocInvalid = (_errors: FieldErrors<UploadDocFormValues>) => {
    if (!selectedFile && !fileError) {
      setFileError("Please choose a document file (PDF, PNG, JPEG, or DOCX).");
    }
    setDocSubmitAttempt((c) => c + 1);
  };

  const handleUploadDocument = async (values: UploadDocFormValues) => {
    if (!selectedFile) {
      setFileError(fileError || "Please choose a document file (PDF, PNG, JPEG, or DOCX).");
      setDocSubmitAttempt((c) => c + 1);
      return;
    }
    setBannerError(null);
    setBannerSuccess(null);
    setDocServerErrors([]);
    try {
      const uploaded = await uploadDoc.mutateAsync({
        file: selectedFile,
        documentType: values.document_type,
        title: values.title || undefined,
        expiryDate: values.expiry_date || undefined,
      });
      docForm.reset({ document_type: "cnic", title: "", expiry_date: "" });
      setSelectedFile(null);
      setFileError(null);
      setFileFieldKey((k) => k + 1);
      setBannerSuccess(`Uploaded '${uploaded.title}' to ${uploaded.storage_provider} vault.`);
      pushToast({
        variant: "success",
        title: "Document uploaded",
        description: `'${uploaded.title}' stored in ${uploaded.storage_provider} vault.`,
      });
    } catch (err: unknown) {
      const mapped = mapErrorToForm(err, DOC_FIELD_NAMES, "Failed to upload document.");
      for (const [field, msg] of Object.entries(mapped.fieldErrors)) {
        docForm.setError(field as keyof UploadDocFormValues, { message: msg });
      }
      if (mapped.formErrors.length > 0) {
        setDocServerErrors(mapped.formErrors);
      }
      setDocSubmitAttempt((c) => c + 1);
      const msg = err instanceof Error ? err.message : "Failed to upload document.";
      pushToast({ variant: "error", title: "Document upload failed", description: msg });
    }
  };

  const handleDownloadDocument = async (documentId: string, fileName: string) => {
    setBannerError(null);
    try {
      await downloadDoc.mutateAsync({ employeeId, documentId, fileName });
    } catch (err: unknown) {
      setBannerError(err instanceof Error ? err.message : "Failed to download document.");
    }
  };

  const handleDeleteDocument = async (documentId: string, title: string) => {
    if (
      typeof window !== "undefined" &&
      !window.confirm(`Are you sure you want to delete '${title}'?`)
    ) {
      return;
    }
    setBannerError(null);
    setBannerSuccess(null);
    try {
      await deleteDoc.mutateAsync(documentId);
      setBannerSuccess(`Deleted document '${title}'.`);
      pushToast({
        variant: "success",
        title: "Document deleted",
        description: `Removed '${title}'.`,
      });
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : "Failed to delete document.";
      setBannerError(msg);
      pushToast({ variant: "error", title: "Delete failed", description: msg });
    }
  };

  return (
    <Sheet
      open
      onOpenChange={(open) => {
        if (!open && !isMutating) {
          onClose();
        }
      }}
    >
      <SheetContent
        ref={contentRef}
        side="right"
        closeLabel="Close employee profile drawer"
        closeDisabled={isMutating}
        onOpenAutoFocus={(e) => {
          e.preventDefault();
          contentRef.current?.focus();
        }}
        onEscapeKeyDown={(e) => {
          if (isMutating) {
            e.preventDefault();
          }
        }}
        onPointerDownOutside={(e) => {
          if (isMutating || isDirty) {
            e.preventDefault();
          }
        }}
        onInteractOutside={(e) => {
          if (isMutating || isDirty) {
            e.preventDefault();
          }
        }}
        className="flex h-full w-full max-w-2xl flex-col gap-0 overflow-hidden border-l border-border bg-card p-0 shadow-2xl"
      >
        <SheetHeader className="border-b border-border bg-background px-6 py-4 pr-12">
          <div className="flex flex-wrap items-center gap-2">
            <SheetTitle className="truncate text-lg font-bold text-foreground">
              <LangText>{profile?.full_name || "Employee Profile"}</LangText>
            </SheetTitle>
            {profile?.employee_code && (
              <Badge variant="outline" className="font-mono text-[10px]">
                {profile.employee_code}
              </Badge>
            )}
            {profile?.status && (
              <Badge variant={profile.status === "active" ? "success" : "warning"}>
                {profile.status.replace("_", " ")}
              </Badge>
            )}
          </div>
          <SheetDescription className="truncate text-xs text-muted-foreground">
            {profile
              ? `${profile.job_title} • ${profile.department_name || "Unassigned"}`
              : "Loading employee profile..."}
          </SheetDescription>
        </SheetHeader>

        {/* Drawer Tabs */}
        <div
          role="tablist"
          aria-label="Employee drawer sections"
          className="flex gap-2 border-b border-border bg-card px-6 pt-3 shrink-0"
        >
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === "profile"}
            onClick={() => setActiveTab("profile")}
            className={`border-b-2 px-3 py-2 text-xs font-bold transition-colors ${
              activeTab === "profile"
                ? "border-primary text-primary"
                : "border-transparent text-muted-foreground hover:text-foreground"
            }`}
          >
            Profile &amp; PII
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === "documents"}
            onClick={() => setActiveTab("documents")}
            className={`border-b-2 px-3 py-2 text-xs font-bold transition-colors ${
              activeTab === "documents"
                ? "border-primary text-primary"
                : "border-transparent text-muted-foreground hover:text-foreground"
            }`}
          >
            Document Vault ({documents.length})
          </button>
        </div>

        {/* Scrollable Body */}
        <div className="flex-1 overflow-y-auto overscroll-contain p-6 space-y-5 text-xs">
          {displayedError && (
            <div
              role="alert"
              className="flex items-center justify-between gap-2 rounded-small border border-destructive/30 bg-destructive/10 px-3.5 py-2.5 text-destructive"
            >
              <div className="flex items-center gap-2">
                <XCircle className="h-4 w-4 text-destructive shrink-0" aria-hidden="true" />
                <span className="font-medium">{displayedError}</span>
              </div>
              {bannerError && (
                <button
                  type="button"
                  onClick={() => setBannerError(null)}
                  className="font-bold text-destructive hover:text-destructive"
                  aria-label="Dismiss error"
                >
                  &times;
                </button>
              )}
            </div>
          )}

          {bannerSuccess && (
            <div
              role="status"
              aria-live="polite"
              className="flex items-center justify-between gap-2 rounded-small border border-success/30 bg-success/10 px-3.5 py-2.5 text-success"
            >
              <div className="flex items-center gap-2">
                <CheckCircle2 className="h-4 w-4 text-success shrink-0" aria-hidden="true" />
                <span className="font-medium">{bannerSuccess}</span>
              </div>
              <button
                type="button"
                onClick={() => setBannerSuccess(null)}
                className="font-bold text-success"
                aria-label="Dismiss status"
              >
                &times;
              </button>
            </div>
          )}

          {/* PROFILE & PII TAB */}
          {activeTab === "profile" && (
            <>
              {isProfileLoading ? (
                <div className="space-y-3 animate-pulse" aria-busy="true">
                  <div className="h-24 rounded-small bg-muted" />
                  <div className="h-32 rounded-small bg-muted" />
                </div>
              ) : profile ? (
                <div className="space-y-6">
                  {canManageProfile && !isEditing && (
                    <div className="flex justify-end">
                      <Button
                        type="button"
                        variant="outline"
                        size="sm"
                        onClick={handleStartEdit}
                        className="inline-flex items-center gap-1.5 text-xs"
                      >
                        <Edit3 className="h-3.5 w-3.5" aria-hidden="true" />
                        Edit Profile
                      </Button>
                    </div>
                  )}

                  {isEditing ? (
                    <Form {...editForm}>
                      <form
                        noValidate
                        data-edit-profile-form="true"
                        onSubmit={editForm.handleSubmit(handleSaveEdit, handleEditInvalid)}
                        className="space-y-4 rounded-small border border-border bg-background p-4"
                      >
                        <ErrorSummary items={editSummaryItems} submitAttempt={editSubmitAttempt} />

                        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                          <FormField
                            control={editForm.control}
                            name="full_name"
                            render={({ field }) => (
                              <FormItem>
                                <FormLabel required>Full Name</FormLabel>
                                <FormControl>
                                  <Input
                                    {...field}
                                    type="text"
                                    required
                                    className="h-8 bg-card text-xs"
                                  />
                                </FormControl>
                                <FormMessage />
                              </FormItem>
                            )}
                          />
                          <FormField
                            control={editForm.control}
                            name="phone"
                            render={({ field }) => (
                              <FormItem>
                                <FormLabel>Phone</FormLabel>
                                <FormControl>
                                  <Input {...field} type="tel" className="h-8 bg-card text-xs" />
                                </FormControl>
                                <FormMessage />
                              </FormItem>
                            )}
                          />
                          <FormField
                            control={editForm.control}
                            name="job_title"
                            render={({ field }) => (
                              <FormItem>
                                <FormLabel required>Job Title</FormLabel>
                                <FormControl>
                                  <Input
                                    {...field}
                                    type="text"
                                    required
                                    className="h-8 bg-card text-xs"
                                  />
                                </FormControl>
                                <FormMessage />
                              </FormItem>
                            )}
                          />
                          <FormField
                            control={editForm.control}
                            name="department_id"
                            render={({ field }) => (
                              <FormItem>
                                <FormLabel>Department</FormLabel>
                                <FormControl>
                                  <Select {...field} className="h-8 bg-card text-xs">
                                    <option value="">Unassigned</option>
                                    {departments.map((d) => (
                                      <option key={d.id} value={d.id}>
                                        {d.name}
                                      </option>
                                    ))}
                                  </Select>
                                </FormControl>
                                <FormMessage />
                              </FormItem>
                            )}
                          />
                          <FormField
                            control={editForm.control}
                            name="manager_id"
                            render={({ field }) => (
                              <FormItem>
                                <FormLabel>Manager</FormLabel>
                                <FormControl>
                                  <Select {...field} className="h-8 bg-card text-xs">
                                    <option value="">None (Root)</option>
                                    {managerOptions
                                      .filter((m) => m.id !== profile.id)
                                      .map((m) => (
                                        <option key={m.id} value={m.id}>
                                          {m.full_name}
                                        </option>
                                      ))}
                                  </Select>
                                </FormControl>
                                <FormMessage />
                              </FormItem>
                            )}
                          />
                          <FormField
                            control={editForm.control}
                            name="employment_type"
                            render={({ field }) => (
                              <FormItem>
                                <FormLabel>Employment Type</FormLabel>
                                <FormControl>
                                  <Select {...field} className="h-8 bg-card text-xs">
                                    <option value="full_time">Full Time</option>
                                    <option value="part_time">Part Time</option>
                                    <option value="contract">Contract</option>
                                    <option value="intern">Intern</option>
                                  </Select>
                                </FormControl>
                                <FormMessage />
                              </FormItem>
                            )}
                          />
                          <FormField
                            control={editForm.control}
                            name="status"
                            render={({ field }) => (
                              <FormItem>
                                <FormLabel>Status</FormLabel>
                                <FormControl>
                                  <Select {...field} className="h-8 bg-card text-xs">
                                    <option value="active">Active</option>
                                    <option value="invited">Invited</option>
                                    <option value="on_leave">On Leave</option>
                                    <option value="terminated">Terminated</option>
                                    <option value="resigned">Resigned</option>
                                  </Select>
                                </FormControl>
                                <FormMessage />
                              </FormItem>
                            )}
                          />
                        </div>

                        {profile.can_edit_sensitive && (
                          <fieldset className="grid grid-cols-1 gap-3 border-t border-border pt-3 sm:grid-cols-2">
                            <legend className="text-[11px] font-semibold uppercase tracking-wide text-muted-foreground">
                              Encrypted Sensitive Identifiers
                            </legend>
                            <FormField
                              control={editForm.control}
                              name="cnic"
                              render={({ field }) => (
                                <FormItem>
                                  <FormLabel>Update CNIC</FormLabel>
                                  <FormControl>
                                    <Input
                                      {...field}
                                      type="text"
                                      placeholder="42101-1234567-1"
                                      className="h-8 bg-card font-mono text-xs"
                                    />
                                  </FormControl>
                                  <FormMessage />
                                </FormItem>
                              )}
                            />
                            <FormField
                              control={editForm.control}
                              name="bank_account"
                              render={({ field }) => (
                                <FormItem>
                                  <FormLabel>Update Bank Account / IBAN</FormLabel>
                                  <FormControl>
                                    <Input
                                      {...field}
                                      type="text"
                                      placeholder="PK36ACME000100001234"
                                      className="h-8 bg-card font-mono text-xs"
                                    />
                                  </FormControl>
                                  <FormMessage />
                                </FormItem>
                              )}
                            />
                          </fieldset>
                        )}

                        <div className="flex justify-end gap-2 pt-2">
                          <Button
                            type="button"
                            variant="outline"
                            size="sm"
                            disabled={updateEmployee.isPending}
                            onClick={() => setIsEditing(false)}
                          >
                            Cancel
                          </Button>
                          <Button
                            type="submit"
                            size="sm"
                            disabled={updateEmployee.isPending}
                            className="bg-primary text-primary-foreground hover:bg-primary-hover"
                          >
                            {updateEmployee.isPending ? "Saving..." : "Save Changes"}
                          </Button>
                        </div>
                      </form>
                    </Form>
                  ) : (
                    <dl className="grid grid-cols-1 gap-3 sm:grid-cols-2 rounded-small border border-border bg-background p-4">
                      <div>
                        <dt className="text-[11px] text-muted-foreground">Work Email</dt>
                        <dd className="font-mono font-semibold text-foreground">
                          {profile.email ?? "—"}
                        </dd>
                      </div>
                      <div>
                        <dt className="text-[11px] text-muted-foreground">Phone</dt>
                        <dd className="font-medium text-foreground">{profile.phone || "—"}</dd>
                      </div>
                      <div>
                        <dt className="text-[11px] text-muted-foreground">Department</dt>
                        <dd className="font-medium text-foreground">
                          {profile.department_name || "Unassigned"}
                        </dd>
                      </div>
                      <div>
                        <dt className="text-[11px] text-muted-foreground">Manager</dt>
                        <dd className="font-medium text-foreground">
                          {profile.manager_name || "Top-level root"}
                        </dd>
                      </div>
                      <div>
                        <dt className="text-[11px] text-muted-foreground">Employment Type</dt>
                        <dd className="capitalize font-medium text-foreground">
                          {profile.employment_type.replace("_", " ")}
                        </dd>
                      </div>
                      <div>
                        <dt className="text-[11px] text-muted-foreground">Join Date</dt>
                        <dd className="font-mono font-medium text-foreground">
                          {profile.join_date ?? "—"}
                        </dd>
                      </div>
                      <div className="sm:col-span-2">
                        <dt className="text-[11px] text-muted-foreground">Last Updated (PKT)</dt>
                        <dd className="text-[11px] text-muted-foreground">
                          {formatDateTime(profile.updated_at)}
                        </dd>
                      </div>
                    </dl>
                  )}

                  {/* ENCRYPTED PII VAULT SECTION */}
                  <div className="rounded-medium border border-border bg-card p-4 shadow-sm space-y-3">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="flex items-center gap-2">
                        <ShieldCheck className="h-4 w-4 text-primary" aria-hidden="true" />
                        <h3 className="text-sm font-bold text-foreground">Encrypted PII Vault</h3>
                      </div>
                      {profile.can_view_sensitive && (
                        <div className="flex items-center gap-2">
                          <Badge variant="primary" className="text-[10px]">
                            AES-256-GCM • Audit-Logged
                          </Badge>
                          <button
                            type="button"
                            aria-pressed={isRevealed}
                            onClick={() => setIsRevealed((prev) => !prev)}
                            className="inline-flex items-center gap-1.5 rounded-small border border-primary/30 bg-background px-2.5 py-1 text-[11px] font-semibold text-primary hover:bg-primary/10"
                          >
                            {isRevealed ? (
                              <>
                                <EyeOff className="h-3.5 w-3.5" aria-hidden="true" />
                                Hide
                              </>
                            ) : (
                              <>
                                <Eye className="h-3.5 w-3.5" aria-hidden="true" />
                                Reveal
                              </>
                            )}
                          </button>
                        </div>
                      )}
                    </div>

                    {profile.can_view_sensitive ? (
                      <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                        <div className="rounded-small border border-border bg-background p-3">
                          <span className="block text-[11px] text-muted-foreground">CNIC</span>
                          <span
                            data-testid="pii-cnic-value"
                            className="mt-0.5 block font-mono text-xs font-bold text-foreground"
                          >
                            {isRevealed
                              ? profile.cnic || "Not set"
                              : profile.cnic_masked || "Not set"}
                          </span>
                        </div>
                        <div className="rounded-small border border-border bg-background p-3">
                          <span className="block text-[11px] text-muted-foreground">
                            Bank Account / IBAN
                          </span>
                          <span
                            data-testid="pii-bank-value"
                            className="mt-0.5 block font-mono text-xs font-bold text-foreground"
                          >
                            {isRevealed
                              ? profile.bank_account || "Not set"
                              : profile.bank_account_masked || "Not set"}
                          </span>
                        </div>
                      </div>
                    ) : (
                      <div className="flex items-start gap-2.5 rounded-small border border-warning/30 bg-warning/10 p-3 text-warning">
                        <Lock className="h-4 w-4 text-warning shrink-0 mt-0.5" aria-hidden="true" />
                        <div>
                          <p className="font-semibold">
                            Restricted — Owner, HR Head, Payroll Admin, or Self Only
                          </p>
                          <p className="mt-0.5 text-[11px]">
                            Sensitive CNIC and bank account fields are never decrypted for
                            unauthorized roles.
                          </p>
                        </div>
                      </div>
                    )}
                  </div>
                </div>
              ) : null}
            </>
          )}

          {/* DOCUMENT VAULT TAB */}
          {activeTab === "documents" && (
            <div className="space-y-5">
              {canManageProfile && (
                <Form {...docForm}>
                  <form
                    noValidate
                    data-upload-doc-form="true"
                    onSubmit={docForm.handleSubmit(handleUploadDocument, handleDocInvalid)}
                    className="space-y-3 rounded-medium border border-border bg-background p-4"
                  >
                    <p className="font-bold text-foreground">Upload Employee Document</p>
                    <ErrorSummary items={docSummaryItems} submitAttempt={docSubmitAttempt} />

                    <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
                      <FormField
                        control={docForm.control}
                        name="document_type"
                        render={({ field }) => (
                          <FormItem>
                            <FormLabel>Document Type</FormLabel>
                            <FormControl>
                              <Select {...field} className="h-8 bg-card text-xs">
                                <option value="cnic">CNIC</option>
                                <option value="contract">Contract</option>
                                <option value="certificate">Certificate</option>
                                <option value="other">Other</option>
                              </Select>
                            </FormControl>
                            <FormMessage />
                          </FormItem>
                        )}
                      />
                      <FormField
                        control={docForm.control}
                        name="title"
                        render={({ field }) => (
                          <FormItem>
                            <FormLabel>Title (Optional)</FormLabel>
                            <FormControl>
                              <Input
                                {...field}
                                type="text"
                                placeholder="e.g. Signed Contract"
                                className="h-8 bg-card text-xs"
                              />
                            </FormControl>
                            <FormMessage />
                          </FormItem>
                        )}
                      />
                      <FormField
                        control={docForm.control}
                        name="expiry_date"
                        render={({ field }) => (
                          <FormItem>
                            <FormLabel>Expiry Date (Optional)</FormLabel>
                            <FormControl>
                              <Input {...field} type="date" className="h-8 bg-card text-xs" />
                            </FormControl>
                            <FormMessage />
                          </FormItem>
                        )}
                      />
                    </div>
                    <div className="flex flex-wrap items-end justify-between gap-3 pt-1">
                      <div className="min-w-0 flex-1">
                        <FileField
                          key={fileFieldKey}
                          id={docFileId}
                          label="File (PDF, PNG, JPEG, DOCX — max 10MB)"
                          rules={EMPLOYEE_DOCUMENT_RULES}
                          file={selectedFile}
                          error={fileError}
                          onFileChange={setSelectedFile}
                          onErrorChange={setFileError}
                          disabled={uploadDoc.isPending}
                        />
                      </div>
                      <Button
                        type="submit"
                        size="sm"
                        disabled={uploadDoc.isPending || !selectedFile}
                        className="bg-primary text-primary-foreground hover:bg-primary-hover inline-flex items-center gap-1.5"
                      >
                        <UploadCloud className="h-3.5 w-3.5" aria-hidden="true" />
                        {uploadDoc.isPending ? "Uploading..." : "Upload Document"}
                      </Button>
                    </div>
                  </form>
                </Form>
              )}

              {isDocsLoading ? (
                <div className="space-y-2 animate-pulse" aria-busy="true">
                  <div className="h-14 rounded-small bg-muted" />
                  <div className="h-14 rounded-small bg-muted" />
                </div>
              ) : documents.length === 0 ? (
                <div className="rounded-small border border-dashed border-border bg-background p-6 text-center text-muted-foreground">
                  No documents uploaded for this employee yet.
                </div>
              ) : (
                <ul className="space-y-2.5">
                  {documents.map((doc) => {
                    const expiryBadge = getExpiryBadgeProps(doc.expiry_date, getDaysUntil);
                    return (
                      <li
                        key={doc.id}
                        className="flex flex-col sm:flex-row sm:items-center justify-between gap-3 rounded-small border border-border bg-card p-3.5"
                      >
                        <div className="flex items-start gap-3 min-w-0">
                          <div className="flex h-9 w-9 shrink-0 items-center justify-center rounded-small bg-muted text-foreground">
                            <FileText className="h-4 w-4" aria-hidden="true" />
                          </div>
                          <div className="min-w-0 space-y-1">
                            <p className="font-bold text-foreground truncate">
                              <LangText>{doc.title}</LangText>
                            </p>
                            <div className="flex flex-wrap items-center gap-1.5">
                              <Badge variant="outline" className="uppercase text-[10px]">
                                {doc.document_type}
                              </Badge>
                              <Badge variant="secondary" className="text-[10px]">
                                {doc.storage_provider === "google_drive"
                                  ? "Google Drive"
                                  : "Local Vault"}
                              </Badge>
                              {expiryBadge && (
                                <Badge
                                  variant="outline"
                                  className={`text-[10px] ${expiryBadge.className}`}
                                >
                                  {expiryBadge.label}
                                </Badge>
                              )}
                              <span className="text-[11px] text-muted-foreground">
                                {formatBytes(doc.size_bytes)}
                              </span>
                            </div>
                          </div>
                        </div>

                        <div className="flex items-center gap-2 shrink-0">
                          <Button
                            type="button"
                            variant="outline"
                            size="sm"
                            onClick={() => void handleDownloadDocument(doc.id, doc.file_name)}
                            disabled={downloadDoc.isPending}
                            className="text-xs h-7 px-2.5 inline-flex items-center gap-1"
                          >
                            <Download className="h-3 w-3" aria-hidden="true" />
                            Download
                          </Button>
                          {canDeleteDocs && (
                            <button
                              type="button"
                              onClick={() => void handleDeleteDocument(doc.id, doc.title)}
                              disabled={deleteDoc.isPending}
                              aria-label={`Delete document ${doc.title}`}
                              className="inline-flex items-center gap-1 rounded-small border border-destructive/30 bg-destructive/10 px-2.5 py-1 text-[11px] font-semibold text-destructive hover:bg-destructive/15 disabled:opacity-50"
                            >
                              <Trash2 className="h-3 w-3" aria-hidden="true" />
                              Delete
                            </button>
                          )}
                        </div>
                      </li>
                    );
                  })}
                </ul>
              )}
            </div>
          )}
        </div>
      </SheetContent>
    </Sheet>
  );
}

export function EmployeeProfileDrawer({
  employeeId,
  onClose,
  departments,
  managerOptions,
}: EmployeeProfileDrawerProps) {
  if (!employeeId) return null;
  return (
    <EmployeeProfileDrawerContent
      key={employeeId}
      employeeId={employeeId}
      onClose={onClose}
      departments={departments}
      managerOptions={managerOptions}
    />
  );
}
