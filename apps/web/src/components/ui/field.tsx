"use client";

import * as React from "react";
import { Slot } from "@radix-ui/react-slot";
import { Label, type LabelProps } from "@/components/ui/label";
import { cn } from "@/lib/utils";

const useIsomorphicLayoutEffect =
  typeof window !== "undefined" ? React.useLayoutEffect : React.useEffect;

interface FieldContextValue {
  controlId: string;
  descriptionId: string;
  errorId: string;
  hasDescription: boolean;
  hasError: boolean;
  setHasDescription: React.Dispatch<React.SetStateAction<boolean>>;
  setHasError: React.Dispatch<React.SetStateAction<boolean>>;
}

const FieldContext = React.createContext<FieldContextValue | null>(null);

export interface FieldProps extends React.HTMLAttributes<HTMLDivElement> {
  controlId?: string;
}

const Field = React.forwardRef<HTMLDivElement, FieldProps>(
  ({ className, controlId: explicitControlId, ...props }, ref) => {
    const generatedId = React.useId();
    const controlId = explicitControlId ?? `${generatedId}-control`;
    const descriptionId = `${controlId}-description`;
    const errorId = `${controlId}-error`;
    const [hasDescription, setHasDescription] = React.useState(false);
    const [hasError, setHasError] = React.useState(false);

    const value = React.useMemo(
      () => ({
        controlId,
        descriptionId,
        errorId,
        hasDescription,
        hasError,
        setHasDescription,
        setHasError,
      }),
      [controlId, descriptionId, errorId, hasDescription, hasError]
    );

    return (
      <FieldContext.Provider value={value}>
        <div ref={ref} className={cn("flex flex-col gap-1.5", className)} {...props} />
      </FieldContext.Provider>
    );
  }
);
Field.displayName = "Field";

const FieldLabel = React.forwardRef<React.ElementRef<typeof Label>, LabelProps>(
  ({ className, htmlFor, ...props }, ref) => {
    const ctx = React.useContext(FieldContext);
    return (
      <Label
        ref={ref}
        htmlFor={htmlFor ?? ctx?.controlId}
        className={cn(ctx?.hasError && "text-destructive", className)}
        {...props}
      />
    );
  }
);
FieldLabel.displayName = "FieldLabel";

const FieldControl = React.forwardRef<
  React.ElementRef<typeof Slot>,
  React.ComponentPropsWithoutRef<typeof Slot>
>(({ ...props }, ref) => {
  const ctx = React.useContext(FieldContext);
  if (!ctx) {
    return <Slot ref={ref} {...props} />;
  }
  const describedBy =
    [ctx.hasDescription ? ctx.descriptionId : null, ctx.hasError ? ctx.errorId : null]
      .filter(Boolean)
      .join(" ") || undefined;

  return (
    <Slot
      ref={ref}
      id={ctx.controlId}
      aria-invalid={ctx.hasError ? "true" : undefined}
      aria-describedby={describedBy}
      {...props}
    />
  );
});
FieldControl.displayName = "FieldControl";

const FieldDescription = React.forwardRef<
  HTMLParagraphElement,
  React.HTMLAttributes<HTMLParagraphElement>
>(({ className, id, ...props }, ref) => {
  const ctx = React.useContext(FieldContext);
  const setHasDescription = ctx?.setHasDescription;

  useIsomorphicLayoutEffect(() => {
    if (!setHasDescription) return;
    setHasDescription(true);
    return () => setHasDescription(false);
  }, [setHasDescription]);

  return (
    <p
      ref={ref}
      id={id ?? ctx?.descriptionId}
      className={cn("text-xs text-muted-foreground", className)}
      {...props}
    />
  );
});
FieldDescription.displayName = "FieldDescription";

export interface FieldErrorProps extends React.HTMLAttributes<HTMLParagraphElement> {
  announce?: "polite" | "assertive";
}

const FieldError = React.forwardRef<HTMLParagraphElement, FieldErrorProps>(
  ({ className, id, children, announce = "polite", ...props }, ref) => {
    const ctx = React.useContext(FieldContext);
    const setHasError = ctx?.setHasError;
    const isVisible = Boolean(children);

    useIsomorphicLayoutEffect(() => {
      if (!setHasError) return;
      setHasError(isVisible);
      return () => setHasError(false);
    }, [isVisible, setHasError]);

    if (!isVisible) {
      return null;
    }
    return (
      <p
        ref={ref}
        id={id ?? ctx?.errorId}
        role={announce === "assertive" ? "alert" : undefined}
        aria-live={announce === "assertive" ? "assertive" : "polite"}
        className={cn("text-xs font-medium text-destructive", className)}
        {...props}
      >
        {children}
      </p>
    );
  }
);
FieldError.displayName = "FieldError";

export { Field, FieldLabel, FieldControl, FieldDescription, FieldError };
