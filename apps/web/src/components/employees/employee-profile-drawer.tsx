"use client";

import React, { useId, useMemo, useRef, useState } from "react";
import { useForm, type FieldErrors } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { z } from "@/lib/zod";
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
import type {
  Department,
  EmployeeProfile,
  EmployeeSummary,
  EmployeeUpdateRequest,
} from "@agentic-hr/contracts";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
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
import { StatePanel } from "@/components/ui/state-panel";
import { useAccess } from "@/hooks/use-access";
import { type AuthenticatedUserContext, useCurrentUser } from "@/hooks/use-current-user";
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
import { describeApiError, formatApiErrorMessage } from "@/lib/api-errors";
import { ApiHttpError, isAbortError, isOfflineError } from "@/lib/api-request";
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

/**
 * Pagination-safe UI affordance helper deciding whether `profile` is a direct report of `currentUser`.
 * Prefers exact `selfEmp.id` (`emp.user_id === currentUser.user_id`) match inside `managerOptions`,
 * and falls back to `profile.manager_email === currentUser.email` ONLY when `selfEmp` is absent
 * from the current paginated slice. Backend RBAC remains strictly authoritative.
 */
export function isDirectReportOfActor(
  profile: EmployeeProfile | null | undefined,
  currentUser: AuthenticatedUserContext | null | undefined,
  managerOptions: EmployeeSummary[]
): boolean {
  if (!profile || !currentUser || !profile.manager_id) return false;
  if (profile.user_id && profile.user_id === currentUser.user_id) return false;

  const selfEmp = managerOptions.find((emp) =>
    Boolean(emp.user_id && emp.user_id === currentUser.user_id)
  );
  if (selfEmp) {
    return profile.id !== selfEmp.id && profile.manager_id === selfEmp.id;
  }

  const managerRow = managerOptions.find((emp) => emp.id === profile.manager_id);
  if (managerRow && managerRow.user_id && managerRow.user_id !== currentUser.user_id) {
    return false;
  }

  return Boolean(
    profile.manager_email &&
    currentUser.email &&
    profile.manager_email.toLowerCase() === currentUser.email.toLowerCase()
  );
}

const editProfileSchema = z.object({
  full_name: z
    .string()
    .trim()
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
  const tabProfileId = useId();
  const tabDocsId = useId();
  const panelProfileId = useId();
  const panelDocsId = useId();
  const tabRefs = useRef<Partial<Record<"profile" | "documents", HTMLButtonElement | null>>>({});
  const docFileId = useId();
  const pushToast = useToastStore((s) => s.pushToast);

  const { formatDateTime, getDaysUntil } = useFormatters();
  const { data: currentUser } = useCurrentUser();
  const access = useAccess();
  const {
    data: profile,
    isLoading: isProfileLoading,
    isFetching: isProfileFetching,
    error: profileError,
    refetch: refetchProfile,
  } = useEmployeeProfile(employeeId);
  const updateEmployee = useUpdateEmployee();

  const {
    data: documents = [],
    isLoading: isDocsLoading,
    isFetching: isDocsFetching,
    error: docsError,
    refetch: refetchDocs,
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
  const [pendingDeleteDoc, setPendingDeleteDoc] = useState<{ id: string; title: string } | null>(
    null
  );
  const [deleteDocError, setDeleteDocError] = useState<string | null>(null);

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

  const isHrAdmin = access.isHrAdmin;
  const isPayrollAdmin = access.isPayrollAdmin;
  const isDirectReport =
    access.role === "manager" &&
    !isHrAdmin &&
    isDirectReportOfActor(profile, currentUser, managerOptions);
  const isSelfProfile = Boolean(
    profile?.user_id && currentUser?.user_id && profile.user_id === currentUser.user_id
  );
  const canViewContactDetails = access.canViewFullDirectory || isSelfProfile;

  const canEditCoreFields = isHrAdmin;
  const canEditManagerFields = isHrAdmin || isDirectReport;
  const canEditSensitiveFields =
    Boolean(profile?.can_edit_sensitive) && (isHrAdmin || isPayrollAdmin);
  const canEditAnyField = canEditCoreFields || canEditManagerFields || canEditSensitiveFields;

  const canUploadDocs = isHrAdmin || isPayrollAdmin || isDirectReport;
  const canUploadCnicDoc = isHrAdmin || isPayrollAdmin;
  const canDeleteDocs = isHrAdmin;

  const defaultDocType: UploadDocFormValues["document_type"] = canUploadCnicDoc
    ? "cnic"
    : "contract";

  const docForm = useForm<UploadDocFormValues>({
    resolver: zodResolver(uploadDocSchema),
    shouldFocusError: false,
    defaultValues: {
      document_type: defaultDocType,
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

  const isProfileOffline = isOfflineError(profileError);
  const isDocsOffline = isOfflineError(docsError);
  const liveProfileError =
    profileError && !isProfileOffline && !isAbortError(profileError)
      ? formatApiErrorMessage(profileError, "Failed to load employee profile.")
      : null;
  const liveDocsError =
    docsError && !isDocsOffline && !isAbortError(docsError)
      ? formatApiErrorMessage(docsError, "Failed to load employee documents.")
      : null;
  const displayedError = bannerError || liveProfileError || liveDocsError;

  const drawerTabs: Array<{
    id: "profile" | "documents";
    domId: string;
    panelId: string;
    label: string;
  }> = [
    { id: "profile", domId: tabProfileId, panelId: panelProfileId, label: "Profile & PII" },
    {
      id: "documents",
      domId: tabDocsId,
      panelId: panelDocsId,
      label: `Document Vault (${documents.length})`,
    },
  ];

  const handleDrawerTabKeyDown = (e: React.KeyboardEvent<HTMLButtonElement>, idx: number) => {
    let nextIdx: number | null = null;
    if (e.key === "ArrowRight") nextIdx = (idx + 1) % drawerTabs.length;
    else if (e.key === "ArrowLeft") nextIdx = (idx - 1 + drawerTabs.length) % drawerTabs.length;
    else if (e.key === "Home") nextIdx = 0;
    else if (e.key === "End") nextIdx = drawerTabs.length - 1;
    if (nextIdx !== null) {
      e.preventDefault();
      const target = drawerTabs[nextIdx];
      if (target) {
        setActiveTab(target.id);
        tabRefs.current[target.id]?.focus();
      }
    }
  };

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
    if (!profile || !canEditAnyField) return;
    setBannerError(null);
    setBannerSuccess(null);
    setEditServerErrors([]);

    // Enforce requiredness only for editable fields (disabled core fields never block Payroll Admin / Manager saves)
    let hasManualError = false;
    if (canEditCoreFields && !values.full_name.trim()) {
      editForm.setError("full_name", { message: "Full name is required." });
      hasManualError = true;
    }
    if (canEditManagerFields && !values.job_title.trim()) {
      editForm.setError("job_title", { message: "Job title is required." });
      hasManualError = true;
    }
    if (hasManualError) {
      setEditSubmitAttempt((c) => c + 1);
      return;
    }

    // Strict role-scoped partial PATCH payload matching backend RBAC whitelist
    const payload: EmployeeUpdateRequest = {};
    if (canEditCoreFields) {
      payload.full_name = values.full_name;
      payload.phone = values.phone ? values.phone : null;
      payload.job_title = values.job_title;
      payload.department_id = values.department_id || null;
      payload.manager_id = values.manager_id || null;
      payload.employment_type = values.employment_type;
      payload.status = values.status;
    } else if (isDirectReport) {
      payload.phone = values.phone ? values.phone : null;
      payload.job_title = values.job_title;
    }

    // Only send PII keys when caller has edit rights AND explicitly edited non-empty values
    if (canEditSensitiveFields) {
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
      if (isAbortError(err)) return;
      const mapped = mapErrorToForm(err, EDIT_FIELD_NAMES, "Failed to update employee profile.");
      for (const [field, msg] of Object.entries(mapped.fieldErrors)) {
        editForm.setError(field as keyof EditProfileFormValues, { message: msg });
      }
      const desc = describeApiError(err, "Failed to update employee profile.");
      const formatted = desc.action ? `${desc.message} ${desc.action}` : desc.message;
      const knownRbac =
        desc.code === "NOT_A_DIRECT_REPORT" ||
        desc.code === "FIELD_EDIT_FORBIDDEN" ||
        desc.code === "PII_EDIT_FORBIDDEN" ||
        desc.code === "USER_LINK_FORBIDDEN" ||
        desc.code === "USER_NOT_IN_TENANT" ||
        desc.code === "USER_ALREADY_LINKED";
      if (knownRbac) {
        setEditServerErrors([formatted]);
      } else if (mapped.formErrors.length > 0) {
        setEditServerErrors(mapped.formErrors);
      } else {
        setEditServerErrors([formatted]);
      }
      setEditSubmitAttempt((c) => c + 1);
      pushToast({
        variant: "error",
        title: knownRbac ? desc.title : "Profile update failed",
        description: formatted,
      });
    }
  };

  const handleDocInvalid = (_errors: FieldErrors<UploadDocFormValues>) => {
    if (!selectedFile && !fileError) {
      setFileError("Please choose a document file (PDF, PNG, JPEG, or DOCX).");
    }
    setDocSubmitAttempt((c) => c + 1);
  };

  const handleUploadDocument = async (values: UploadDocFormValues) => {
    if (!canUploadDocs) return;
    if (!selectedFile) {
      setFileError(fileError || "Please choose a document file (PDF, PNG, JPEG, or DOCX).");
      setDocSubmitAttempt((c) => c + 1);
      return;
    }
    const safeDocType: UploadDocFormValues["document_type"] =
      values.document_type === "cnic" && !canUploadCnicDoc ? "contract" : values.document_type;
    setBannerError(null);
    setBannerSuccess(null);
    setDocServerErrors([]);
    try {
      const uploaded = await uploadDoc.mutateAsync({
        file: selectedFile,
        documentType: safeDocType,
        title: values.title || undefined,
        expiryDate: values.expiry_date || undefined,
      });
      docForm.reset({ document_type: defaultDocType, title: "", expiry_date: "" });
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
      if (isAbortError(err)) return;
      const mapped = mapErrorToForm(err, DOC_FIELD_NAMES, "Failed to upload document.");
      for (const [field, msg] of Object.entries(mapped.fieldErrors)) {
        docForm.setError(field as keyof UploadDocFormValues, { message: msg });
      }
      const desc = describeApiError(err, "Failed to upload document.");
      const formatted = desc.action ? `${desc.message} ${desc.action}` : desc.message;
      const knownCode =
        desc.code === "CNIC_DOCUMENT_RESTRICTED" ||
        desc.code === "NOT_A_DIRECT_REPORT" ||
        desc.code === "STORAGE_INTEGRITY_FAILURE";
      if (knownCode) {
        setDocServerErrors([formatted]);
      } else if (mapped.formErrors.length > 0) {
        setDocServerErrors(mapped.formErrors);
      } else {
        setDocServerErrors([formatted]);
      }
      setDocSubmitAttempt((c) => c + 1);
      pushToast({
        variant: "error",
        title: knownCode ? desc.title : "Document upload failed",
        description: formatted,
      });
    }
  };

  const handleDownloadDocument = async (documentId: string, fileName: string) => {
    setBannerError(null);
    try {
      await downloadDoc.mutateAsync({ employeeId, documentId, fileName });
    } catch (err: unknown) {
      if (isAbortError(err)) return;
      setBannerError(formatApiErrorMessage(err, "Failed to download document."));
    }
  };

  const handleRequestDeleteDocument = (documentId: string, title: string) => {
    if (!canDeleteDocs) return;
    setDeleteDocError(null);
    setPendingDeleteDoc({ id: documentId, title });
  };

  const handleConfirmDeleteDocument = async () => {
    if (!canDeleteDocs || !pendingDeleteDoc || deleteDoc.isPending) return;
    const target = pendingDeleteDoc;
    setBannerError(null);
    setBannerSuccess(null);
    setDeleteDocError(null);
    try {
      await deleteDoc.mutateAsync(target.id);
      setPendingDeleteDoc(null);
      setBannerSuccess(`Deleted document '${target.title}'.`);
      pushToast({
        variant: "success",
        title: "Document deleted",
        description: `Removed '${target.title}'.`,
      });
    } catch (err: unknown) {
      if (isAbortError(err)) return;
      const msg = formatApiErrorMessage(err, "Failed to delete document.");
      setDeleteDocError(msg);
      setBannerError(msg);
      pushToast({ variant: "error", title: "Delete failed", description: msg });
    }
  };

  return (
    <Sheet
      open
      onOpenChange={(open) => {
        if (!open && !isMutating && pendingDeleteDoc === null) {
          onClose();
        }
      }}
    >
      <SheetContent
        ref={contentRef}
        side="right"
        closeLabel="Close employee profile drawer"
        closeDisabled={isMutating || pendingDeleteDoc !== null}
        onOpenAutoFocus={(e) => {
          e.preventDefault();
          contentRef.current?.focus();
        }}
        onEscapeKeyDown={(e) => {
          if (isMutating || pendingDeleteDoc !== null) {
            e.preventDefault();
          }
        }}
        onPointerDownOutside={(e) => {
          if (isMutating || isDirty || pendingDeleteDoc !== null) {
            e.preventDefault();
          }
        }}
        onInteractOutside={(e) => {
          if (isMutating || isDirty || pendingDeleteDoc !== null) {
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
            {profile?.employee_code ? (
              <Badge variant="outline" className="font-mono text-[10px]">
                {profile.employee_code}
              </Badge>
            ) : (
              profile &&
              !canViewContactDetails && (
                <Badge
                  variant="outline"
                  aria-label="Employee code restricted by role"
                  className="text-[10px]"
                >
                  Restricted
                </Badge>
              )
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
          {drawerTabs.map((tab, idx) => {
            const selected = activeTab === tab.id;
            return (
              <button
                key={tab.id}
                ref={(el) => {
                  tabRefs.current[tab.id] = el;
                }}
                id={tab.domId}
                type="button"
                role="tab"
                aria-selected={selected}
                aria-controls={tab.panelId}
                tabIndex={selected ? 0 : -1}
                onClick={() => setActiveTab(tab.id)}
                onKeyDown={(e) => handleDrawerTabKeyDown(e, idx)}
                className={`border-b-2 px-3 py-2 text-xs font-bold transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring ${
                  selected
                    ? "border-primary text-primary"
                    : "border-transparent text-muted-foreground hover:text-foreground"
                }`}
              >
                {tab.label}
              </button>
            );
          })}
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
            <div role="tabpanel" id={panelProfileId} aria-labelledby={tabProfileId}>
              {isProfileLoading ? (
                <div className="space-y-3 animate-pulse" role="status" aria-busy="true">
                  <div className="h-24 rounded-small bg-muted" />
                  <div className="h-32 rounded-small bg-muted" />
                </div>
              ) : isProfileOffline && !profile ? (
                <StatePanel
                  variant="offline"
                  title="Can't load employee profile"
                  actionLabel="Retry"
                  onAction={() => void refetchProfile()}
                  actionLoading={isProfileFetching}
                />
              ) : profileError && !profile ? (
                (() => {
                  const desc = describeApiError(profileError, "Failed to load employee profile.");
                  return (
                    <StatePanel
                      variant="http_error"
                      title={desc.title}
                      description={desc.action ? `${desc.message} ${desc.action}` : desc.message}
                      statusCode={
                        profileError instanceof ApiHttpError ? profileError.status : undefined
                      }
                      errorCode={desc.code ?? undefined}
                      actionLabel="Retry"
                      onAction={() => void refetchProfile()}
                      actionLoading={isProfileFetching}
                    />
                  );
                })()
              ) : profile ? (
                <div className="space-y-6">
                  {canEditAnyField && !isEditing && (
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

                        {!canEditCoreFields && isDirectReport && (
                          <p className="text-[11px] text-muted-foreground rounded-small border border-border bg-card px-3 py-2">
                            Manager scope: you may update <strong>Phone</strong> and{" "}
                            <strong>Job Title</strong> for direct reports. Other fields are
                            read-only.
                          </p>
                        )}
                        {!canEditCoreFields && !isDirectReport && canEditSensitiveFields && (
                          <p className="text-[11px] text-muted-foreground rounded-small border border-border bg-card px-3 py-2">
                            Payroll Admin scope: you may update encrypted <strong>CNIC</strong> and{" "}
                            <strong>Bank Account / IBAN</strong> identifiers only. Core employment
                            fields are read-only.
                          </p>
                        )}

                        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                          <FormField
                            control={editForm.control}
                            name="full_name"
                            render={({ field }) => (
                              <FormItem>
                                <FormLabel required={canEditCoreFields}>Full Name</FormLabel>
                                <FormControl>
                                  <Input
                                    {...field}
                                    type="text"
                                    disabled={!canEditCoreFields}
                                    required={canEditCoreFields}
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
                                  <Input
                                    {...field}
                                    type="tel"
                                    disabled={!canEditManagerFields}
                                    className="h-8 bg-card text-xs"
                                  />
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
                                <FormLabel required={canEditManagerFields}>Job Title</FormLabel>
                                <FormControl>
                                  <Input
                                    {...field}
                                    type="text"
                                    disabled={!canEditManagerFields}
                                    required={canEditManagerFields}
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
                                  <Select
                                    {...field}
                                    disabled={!canEditCoreFields}
                                    className="h-8 bg-card text-xs"
                                  >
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
                                  <Select
                                    {...field}
                                    disabled={!canEditCoreFields}
                                    className="h-8 bg-card text-xs"
                                  >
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
                                  <Select
                                    {...field}
                                    disabled={!canEditCoreFields}
                                    className="h-8 bg-card text-xs"
                                  >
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
                                  <Select
                                    {...field}
                                    disabled={!canEditCoreFields}
                                    className="h-8 bg-card text-xs"
                                  >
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

                        {canEditSensitiveFields && (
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
                          {profile.email ??
                            (!canViewContactDetails ? (
                              <span
                                aria-label="Work email restricted by role"
                                className="font-sans italic font-normal text-muted-foreground"
                              >
                                Restricted
                              </span>
                            ) : (
                              "—"
                            ))}
                        </dd>
                      </div>
                      <div>
                        <dt className="text-[11px] text-muted-foreground">Phone</dt>
                        <dd className="font-medium text-foreground">
                          {profile.phone ||
                            (!canViewContactDetails ? (
                              <span
                                aria-label="Phone number restricted by role"
                                className="italic font-normal text-muted-foreground"
                              >
                                Restricted
                              </span>
                            ) : (
                              "—"
                            ))}
                        </dd>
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
                          {profile.join_date ??
                            (!canViewContactDetails ? (
                              <span
                                aria-label="Join date restricted by role"
                                className="font-sans italic font-normal text-muted-foreground"
                              >
                                Restricted
                              </span>
                            ) : (
                              "—"
                            ))}
                        </dd>
                      </div>
                      <div className="sm:col-span-2">
                        <dt className="text-[11px] text-muted-foreground">Last Updated</dt>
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
                            aria-label={
                              isRevealed
                                ? "Hide sensitive CNIC and bank account details"
                                : "Reveal sensitive CNIC and bank account details"
                            }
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
            </div>
          )}

          {/* DOCUMENT VAULT TAB */}
          {activeTab === "documents" && (
            <div role="tabpanel" id={panelDocsId} aria-labelledby={tabDocsId} className="space-y-5">
              {canUploadDocs && (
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
                              <Select
                                {...field}
                                value={
                                  field.value === "cnic" && !canUploadCnicDoc
                                    ? "contract"
                                    : field.value
                                }
                                className="h-8 bg-card text-xs"
                              >
                                {canUploadCnicDoc && <option value="cnic">CNIC</option>}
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
                <div className="space-y-2 animate-pulse" role="status" aria-busy="true">
                  <div className="h-14 rounded-small bg-muted" />
                  <div className="h-14 rounded-small bg-muted" />
                </div>
              ) : isDocsOffline && documents.length === 0 ? (
                <StatePanel
                  variant="offline"
                  title="Document vault unavailable"
                  actionLabel="Retry"
                  onAction={() => void refetchDocs()}
                  actionLoading={isDocsFetching}
                />
              ) : docsError && documents.length === 0 ? (
                (() => {
                  const desc = describeApiError(docsError, "Failed to load employee documents.");
                  return (
                    <StatePanel
                      variant="http_error"
                      title={desc.title}
                      description={desc.action ? `${desc.message} ${desc.action}` : desc.message}
                      statusCode={docsError instanceof ApiHttpError ? docsError.status : undefined}
                      errorCode={desc.code ?? undefined}
                      actionLabel="Retry"
                      onAction={() => void refetchDocs()}
                      actionLoading={isDocsFetching}
                    />
                  );
                })()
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
                            aria-label={`Download document ${doc.title}`}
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
                              onClick={() => handleRequestDeleteDocument(doc.id, doc.title)}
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

      <ConfirmDialog
        open={pendingDeleteDoc !== null}
        onOpenChange={(open) => {
          if (!open) {
            setPendingDeleteDoc(null);
            setDeleteDocError(null);
          }
        }}
        title="Delete Employee Document"
        description={
          pendingDeleteDoc
            ? `Are you sure you want to delete '${pendingDeleteDoc.title}'? This removes the document record from the employee vault.`
            : ""
        }
        confirmLabel="Delete Document"
        pendingLabel="Deleting..."
        cancelLabel="Cancel"
        destructive
        isPending={deleteDoc.isPending}
        error={deleteDocError}
        onConfirm={handleConfirmDeleteDocument}
      />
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
