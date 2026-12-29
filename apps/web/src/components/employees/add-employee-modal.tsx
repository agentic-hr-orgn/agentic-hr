"use client";

import React, { useMemo, useRef, useState } from "react";
import { UserPlus } from "lucide-react";
import { useForm, type FieldErrors } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { z } from "@/lib/zod";
import type { Department, EmployeeCreateRequest, EmployeeSummary } from "@agentic-hr/contracts";
import { Button } from "@/components/ui/button";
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
import { useCreateEmployee } from "@/hooks/use-employees";
import { useFormatters } from "@/hooks/use-formatters";
import { describeApiError } from "@/lib/api-errors";
import { isAbortError } from "@/lib/api-request";
import { mapErrorToForm, useReturnFocus } from "@/lib/form-utils";
import {
  MAX_EMPLOYEE_BANK_CHARS,
  MAX_EMPLOYEE_CNIC_CHARS,
  MAX_EMPLOYEE_EMAIL_CHARS,
  MAX_EMPLOYEE_JOB_TITLE_CHARS,
  MAX_EMPLOYEE_NAME_CHARS,
  MAX_EMPLOYEE_PHONE_CHARS,
  countCodePoints,
} from "@/lib/limits";
import { useToastStore } from "@/stores/toast-store";

interface AddEmployeeModalProps {
  onClose: () => void;
  departments: Department[];
  managerOptions: EmployeeSummary[];
  canEditSensitive: boolean;
}

const addEmployeeSchema = z.object({
  full_name: z
    .string()
    .trim()
    .min(1, "Full name is required.")
    .refine(
      (v) => countCodePoints(v) <= MAX_EMPLOYEE_NAME_CHARS,
      `Full name must be at most ${MAX_EMPLOYEE_NAME_CHARS} characters.`
    ),
  email: z
    .string()
    .trim()
    .min(3, "Work email is required.")
    .regex(/^[^@\s]+@[^@\s]+\.[^@\s]+$/, "Enter a valid work email address.")
    .refine(
      (v) => countCodePoints(v) <= MAX_EMPLOYEE_EMAIL_CHARS,
      `Work email must be at most ${MAX_EMPLOYEE_EMAIL_CHARS} characters.`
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
  join_date: z.string().regex(/^\d{4}-\d{2}-\d{2}$/, "Join date is required."),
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

type AddEmployeeFormValues = z.infer<typeof addEmployeeSchema>;

const FIELD_NAMES: readonly (keyof AddEmployeeFormValues)[] = [
  "full_name",
  "email",
  "phone",
  "job_title",
  "department_id",
  "manager_id",
  "employment_type",
  "join_date",
  "cnic",
  "bank_account",
];

const FIELD_LABELS: Record<keyof AddEmployeeFormValues, string> = {
  full_name: "Full Name",
  email: "Work Email",
  phone: "Phone (Optional)",
  job_title: "Job Title",
  department_id: "Department",
  manager_id: "Reporting Manager",
  employment_type: "Employment Type",
  join_date: "Join Date",
  cnic: "CNIC (Optional)",
  bank_account: "Bank Account / IBAN (Optional)",
};

export function AddEmployeeModal({
  onClose,
  departments,
  managerOptions,
  canEditSensitive,
}: AddEmployeeModalProps) {
  useReturnFocus(true);

  const createEmployee = useCreateEmployee();
  const pushToast = useToastStore((s) => s.pushToast);
  const firstInputRef = useRef<HTMLInputElement | null>(null);
  const [serverErrors, setServerErrors] = useState<string[]>([]);
  const [submitAttempt, setSubmitAttempt] = useState(0);

  const { getTodayDateString } = useFormatters();
  const form = useForm<AddEmployeeFormValues>({
    resolver: zodResolver(addEmployeeSchema),
    shouldFocusError: false,
    defaultValues: {
      full_name: "",
      email: "",
      phone: "",
      department_id: "",
      manager_id: "",
      job_title: "",
      employment_type: "full_time",
      join_date: getTodayDateString(),
      cnic: "",
      bank_account: "",
    },
  });

  const isSubmitting = createEmployee.isPending || form.formState.isSubmitting;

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

  const handleInvalid = (_errors: FieldErrors<AddEmployeeFormValues>) => {
    setSubmitAttempt((c) => c + 1);
  };

  const handleValidSubmit = async (values: AddEmployeeFormValues) => {
    setServerErrors([]);

    const payload: EmployeeCreateRequest = {
      full_name: values.full_name,
      email: values.email.toLowerCase(),
      phone: values.phone ? values.phone : null,
      department_id: values.department_id || null,
      manager_id: values.manager_id || null,
      job_title: values.job_title,
      employment_type: values.employment_type,
      join_date: values.join_date,
      status: "active",
    };

    if (canEditSensitive) {
      if (values.cnic) payload.cnic = values.cnic;
      if (values.bank_account) payload.bank_account = values.bank_account;
    }

    try {
      const created = await createEmployee.mutateAsync(payload);
      pushToast({
        variant: "success",
        title: "Employee added",
        description: `${created.full_name} saved in PostgreSQL & queued for Sheets sync.`,
      });
      onClose();
    } catch (err: unknown) {
      if (isAbortError(err)) return;
      const mapped = mapErrorToForm(err, FIELD_NAMES, "Failed to create employee record.");
      for (const [field, message] of Object.entries(mapped.fieldErrors)) {
        if (message) {
          form.setError(field as keyof AddEmployeeFormValues, { message });
        }
      }
      const desc = describeApiError(err, "Failed to create employee record.");
      const formatted = desc.action ? `${desc.message} ${desc.action}` : desc.message;
      const hasKnownCode =
        desc.code === "USER_NOT_IN_TENANT" ||
        desc.code === "USER_ALREADY_LINKED" ||
        desc.code === "FIELD_EDIT_FORBIDDEN" ||
        desc.code === "PII_EDIT_FORBIDDEN" ||
        desc.code === "USER_LINK_FORBIDDEN";
      setServerErrors(
        hasKnownCode ? [formatted] : mapped.formErrors.length > 0 ? mapped.formErrors : [formatted]
      );
      setSubmitAttempt((c) => c + 1);
      pushToast({
        variant: "error",
        title: hasKnownCode ? desc.title : "Could not add employee",
        description: hasKnownCode ? formatted : (mapped.formErrors[0] ?? formatted),
      });
    }
  };

  return (
    <Dialog
      open={true}
      onOpenChange={(nextOpen) => {
        if (!nextOpen && !isSubmitting) {
          onClose();
        }
      }}
    >
      <DialogContent
        closeLabel="Close add employee modal"
        closeDisabled={isSubmitting}
        onOpenAutoFocus={(e) => {
          if (firstInputRef.current) {
            e.preventDefault();
            firstInputRef.current.focus();
          }
        }}
        onEscapeKeyDown={(e) => {
          if (isSubmitting) e.preventDefault();
        }}
        onInteractOutside={(e) => {
          if (isSubmitting || form.formState.isDirty) e.preventDefault();
        }}
        className="max-w-2xl p-0 gap-0"
      >
        <DialogHeader className="border-b border-border bg-background px-6 py-4">
          <div className="flex items-center gap-2.5">
            <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-small bg-primary/10 text-primary">
              <UserPlus className="h-4 w-4" aria-hidden="true" />
            </div>
            <div>
              <DialogTitle className="text-base font-bold">Add New Employee</DialogTitle>
              <DialogDescription className="text-[11px]">
                Persists to PostgreSQL with automatic Google Sheets sync queueing.
              </DialogDescription>
            </div>
          </div>
        </DialogHeader>

        <Form {...form}>
          <form
            noValidate
            onSubmit={form.handleSubmit(handleValidSubmit, handleInvalid)}
            className="space-y-4 p-6 text-xs"
          >
            <ErrorSummary items={summaryItems} submitAttempt={submitAttempt} />

            <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
              <FormField
                control={form.control}
                name="full_name"
                render={({ field }) => (
                  <FormItem>
                    <FormLabel required>Full Name</FormLabel>
                    <FormControl>
                      <Input
                        {...field}
                        ref={(el) => {
                          field.ref(el);
                          firstInputRef.current = el;
                        }}
                        type="text"
                        required
                        placeholder="e.g. Ayesha Siddiqa"
                      />
                    </FormControl>
                    <FormMessage />
                  </FormItem>
                )}
              />

              <FormField
                control={form.control}
                name="email"
                render={({ field }) => (
                  <FormItem>
                    <FormLabel required>Work Email</FormLabel>
                    <FormControl>
                      <Input
                        {...field}
                        type="email"
                        required
                        autoComplete="email"
                        autoCorrect="off"
                        autoCapitalize="none"
                        spellCheck={false}
                        placeholder="ayesha@acme-tech.example"
                      />
                    </FormControl>
                    <FormMessage />
                  </FormItem>
                )}
              />

              <FormField
                control={form.control}
                name="phone"
                render={({ field }) => (
                  <FormItem>
                    <FormLabel>Phone (Optional)</FormLabel>
                    <FormControl>
                      <Input {...field} type="tel" placeholder="+92-300-1234567" />
                    </FormControl>
                    <FormMessage />
                  </FormItem>
                )}
              />

              <FormField
                control={form.control}
                name="job_title"
                render={({ field }) => (
                  <FormItem>
                    <FormLabel required>Job Title</FormLabel>
                    <FormControl>
                      <Input
                        {...field}
                        type="text"
                        required
                        placeholder="e.g. Senior Backend Engineer"
                      />
                    </FormControl>
                    <FormMessage />
                  </FormItem>
                )}
              />

              <FormField
                control={form.control}
                name="department_id"
                render={({ field }) => (
                  <FormItem>
                    <FormLabel>Department</FormLabel>
                    <FormControl>
                      <Select {...field}>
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
                control={form.control}
                name="manager_id"
                render={({ field }) => (
                  <FormItem>
                    <FormLabel>Reporting Manager</FormLabel>
                    <FormControl>
                      <Select {...field}>
                        <option value="">None (Top-Level Root)</option>
                        {managerOptions.map((m) => (
                          <option key={m.id} value={m.id}>
                            {m.full_name} ({m.job_title})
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
                name="employment_type"
                render={({ field }) => (
                  <FormItem>
                    <FormLabel>Employment Type</FormLabel>
                    <FormControl>
                      <Select {...field}>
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
                control={form.control}
                name="join_date"
                render={({ field }) => (
                  <FormItem>
                    <FormLabel required>Join Date</FormLabel>
                    <FormControl>
                      <Input {...field} type="date" required />
                    </FormControl>
                    <FormMessage />
                  </FormItem>
                )}
              />
            </div>

            {canEditSensitive && (
              <fieldset className="rounded-small border border-border bg-background p-3.5 space-y-3">
                <legend className="px-1 text-[11px] font-bold uppercase tracking-wider text-foreground">
                  Encrypted Sensitive Identifiers (AES-256-GCM)
                </legend>
                <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                  <FormField
                    control={form.control}
                    name="cnic"
                    render={({ field }) => (
                      <FormItem>
                        <FormLabel>CNIC (Optional)</FormLabel>
                        <FormControl>
                          <Input
                            {...field}
                            type="text"
                            placeholder="42101-1234567-1"
                            className="font-mono text-xs"
                          />
                        </FormControl>
                        <FormMessage />
                      </FormItem>
                    )}
                  />
                  <FormField
                    control={form.control}
                    name="bank_account"
                    render={({ field }) => (
                      <FormItem>
                        <FormLabel>Bank Account / IBAN (Optional)</FormLabel>
                        <FormControl>
                          <Input
                            {...field}
                            type="text"
                            placeholder="PK36ACME000100001234"
                            className="font-mono text-xs"
                          />
                        </FormControl>
                        <FormMessage />
                      </FormItem>
                    )}
                  />
                </div>
              </fieldset>
            )}

            <DialogFooter className="border-t border-border pt-4">
              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={onClose}
                disabled={isSubmitting}
              >
                Cancel
              </Button>
              <Button
                type="submit"
                size="sm"
                disabled={isSubmitting}
                className="bg-primary text-primary-foreground hover:bg-primary-hover"
              >
                {isSubmitting ? "Saving Employee..." : "Create Employee"}
              </Button>
            </DialogFooter>
          </form>
        </Form>
      </DialogContent>
    </Dialog>
  );
}
