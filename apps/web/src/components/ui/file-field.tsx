"use client";

import * as React from "react";
import { UploadCloud } from "lucide-react";
import {
  buildAcceptAttribute,
  validateUploadFile,
  type UploadRuleSet,
} from "@/lib/upload-validation";
import {
  Field,
  FieldControl,
  FieldDescription,
  FieldError,
  FieldLabel,
} from "@/components/ui/field";
import { cn } from "@/lib/utils";

export interface FileFieldProps {
  id?: string;
  name?: string;
  label: string;
  labelClassName?: string;
  rules: UploadRuleSet;
  file: File | null;
  onFileChange: (file: File | null) => void;
  onErrorChange?: (error: string | null) => void;
  error?: string | null;
  description?: string;
  disabled?: boolean;
  required?: boolean;
  variant?: "inline" | "dropzone";
  dropzoneTitle?: string;
  dropzoneSubtitle?: string;
  buttonLabel?: string;
  announceError?: "polite" | "assertive";
  className?: string;
  inputRef?: React.MutableRefObject<HTMLInputElement | null>;
}

export function FileField({
  id,
  name,
  label,
  labelClassName,
  rules,
  file,
  onFileChange,
  onErrorChange,
  error,
  description,
  disabled = false,
  required = false,
  variant = "inline",
  dropzoneTitle,
  dropzoneSubtitle,
  buttonLabel = "Choose File",
  announceError = "polite",
  className,
  inputRef: externalRef,
}: FileFieldProps) {
  const internalRef = React.useRef<HTMLInputElement | null>(null);
  const [internalError, setInternalError] = React.useState<string | null>(null);
  const [isDragActive, setIsDragActive] = React.useState(false);

  const setRef = (node: HTMLInputElement | null) => {
    internalRef.current = node;
    if (externalRef) {
      externalRef.current = node;
    }
  };

  const accept = buildAcceptAttribute(rules);
  const displayedError = error ?? internalError;

  const resetNativeInput = () => {
    if (internalRef.current) {
      internalRef.current.value = "";
    }
  };

  const processCandidate = (picked: File | null | undefined) => {
    if (!picked) {
      setInternalError(null);
      onErrorChange?.(null);
      onFileChange(null);
      return;
    }

    const result = validateUploadFile(picked, rules);
    if (!result.ok) {
      resetNativeInput();
      setInternalError(result.message);
      onErrorChange?.(result.message);
      onFileChange(null);
      return;
    }

    setInternalError(null);
    onErrorChange?.(null);
    onFileChange(picked);
  };

  if (variant === "dropzone") {
    return (
      <Field controlId={id} className={className}>
        <div
          onDragOver={(e) => {
            if (disabled) return;
            e.preventDefault();
            setIsDragActive(true);
          }}
          onDragLeave={() => setIsDragActive(false)}
          onDrop={(e) => {
            e.preventDefault();
            setIsDragActive(false);
            if (disabled) return;
            processCandidate(e.dataTransfer.files?.[0] ?? null);
          }}
          className={cn(
            "rounded-medium border-2 border-dashed p-5 text-center transition-colors",
            displayedError
              ? "border-destructive/60 bg-destructive/5"
              : isDragActive
                ? "border-primary bg-primary/5"
                : "border-input bg-background hover:border-primary/60"
          )}
        >
          <UploadCloud className="mx-auto mb-2 h-8 w-8 text-primary" aria-hidden="true" />
          {dropzoneTitle && (
            <p className="text-sm font-semibold text-foreground">{dropzoneTitle}</p>
          )}
          {dropzoneSubtitle && (
            <p className="mt-1 text-xs text-muted-foreground">{dropzoneSubtitle}</p>
          )}
          <div className="mt-3 flex flex-col items-center gap-2">
            <FieldLabel
              required={required}
              className={cn(
                "inline-flex items-center gap-2 rounded-small px-4 py-2 text-xs font-semibold text-primary-foreground transition-colors",
                !disabled
                  ? "cursor-pointer bg-primary hover:bg-primary-hover"
                  : "cursor-not-allowed bg-primary/50",
                labelClassName
              )}
            >
              <UploadCloud className="h-3.5 w-3.5" aria-hidden="true" />
              <span>{buttonLabel}</span>
              <span className="sr-only">{label}</span>
            </FieldLabel>
            <FieldControl>
              <input
                ref={setRef}
                name={name}
                type="file"
                accept={accept}
                multiple={false}
                required={required}
                disabled={disabled}
                onChange={(e) => processCandidate(e.target.files?.[0] ?? null)}
                className="sr-only"
              />
            </FieldControl>
            {file && (
              <p className="text-[11px] font-medium text-foreground truncate max-w-full">
                Selected: {file.name}
              </p>
            )}
          </div>
        </div>
        {description && <FieldDescription>{description}</FieldDescription>}
        <FieldError announce={announceError}>{displayedError}</FieldError>
      </Field>
    );
  }

  return (
    <Field controlId={id} className={className}>
      <FieldLabel required={required} className={labelClassName}>
        {label}
      </FieldLabel>
      <FieldControl>
        <input
          ref={setRef}
          name={name}
          type="file"
          accept={accept}
          multiple={false}
          required={required}
          disabled={disabled}
          onChange={(e) => processCandidate(e.target.files?.[0] ?? null)}
          className={cn(
            "w-full text-xs text-muted-foreground file:mr-3 file:rounded-small file:border-0 file:bg-primary/10 file:px-3 file:py-1.5 file:text-xs file:font-semibold file:text-primary hover:file:bg-primary/20 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:cursor-not-allowed disabled:opacity-60",
            displayedError && "text-destructive"
          )}
        />
      </FieldControl>
      {file && (
        <p className="text-[11px] font-medium text-foreground truncate">Selected: {file.name}</p>
      )}
      {description && <FieldDescription>{description}</FieldDescription>}
      <FieldError announce={announceError}>{displayedError}</FieldError>
    </Field>
  );
}
