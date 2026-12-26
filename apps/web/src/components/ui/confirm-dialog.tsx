"use client";

import * as React from "react";
import { Alert, AlertDescription } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";

export interface ConfirmDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  title: string;
  description: string;
  confirmLabel?: string;
  cancelLabel?: string;
  pendingLabel?: string;
  destructive?: boolean;
  isPending?: boolean;
  error?: string | null;
  onConfirm: () => void | Promise<void>;
}

/**
 * Accessible Radix confirmation dialog replacing native window.confirm().
 * - Always renders DialogTitle + DialogDescription.
 * - Focuses the safe Cancel action first when destructive=true.
 * - Locks close controls, Escape, and outside clicks while isPending=true.
 * - Renders inline role="alert" error feedback inside the dialog body.
 * - Relies on Radix Dialog for focus containment and return-focus to opener on close.
 */
export function ConfirmDialog({
  open,
  onOpenChange,
  title,
  description,
  confirmLabel = "Confirm",
  cancelLabel = "Cancel",
  pendingLabel,
  destructive = false,
  isPending = false,
  error = null,
  onConfirm,
}: ConfirmDialogProps) {
  const cancelButtonRef = React.useRef<HTMLButtonElement | null>(null);
  const openerRef = React.useRef<HTMLElement | null>(null);

  React.useEffect(() => {
    if (open && typeof document !== "undefined") {
      const active = document.activeElement;
      if (active instanceof HTMLElement && active !== document.body) {
        openerRef.current = active;
      }
    }
  }, [open]);

  const handleOpenChange = (nextOpen: boolean) => {
    if (!nextOpen && isPending) {
      return;
    }
    onOpenChange(nextOpen);
  };

  const handleConfirmClick = () => {
    if (isPending) return;
    void onConfirm();
  };

  const resolvedConfirmText = isPending ? (pendingLabel ?? `${confirmLabel}...`) : confirmLabel;

  return (
    <Dialog open={open} onOpenChange={handleOpenChange}>
      <DialogContent
        role={destructive ? "alertdialog" : "dialog"}
        closeDisabled={isPending}
        closeLabel="Close confirmation dialog"
        onOpenAutoFocus={(event) => {
          if (destructive && cancelButtonRef.current) {
            event.preventDefault();
            cancelButtonRef.current.focus();
          }
        }}
        onCloseAutoFocus={(event) => {
          const target = openerRef.current;
          openerRef.current = null;
          if (target && target.isConnected) {
            event.preventDefault();
            target.focus();
          }
        }}
        onEscapeKeyDown={(event) => {
          if (isPending) {
            event.preventDefault();
          }
        }}
        onPointerDownOutside={(event) => {
          if (isPending) {
            event.preventDefault();
          }
        }}
        onInteractOutside={(event) => {
          if (isPending) {
            event.preventDefault();
          }
        }}
        className="max-w-md"
      >
        <DialogHeader>
          <DialogTitle>{title}</DialogTitle>
          <DialogDescription>{description}</DialogDescription>
        </DialogHeader>

        {error && (
          <Alert variant="destructive">
            <AlertDescription>{error}</AlertDescription>
          </Alert>
        )}

        <DialogFooter className="pt-2">
          <Button
            ref={cancelButtonRef}
            type="button"
            variant="outline"
            size="sm"
            disabled={isPending}
            onClick={() => handleOpenChange(false)}
          >
            {cancelLabel}
          </Button>
          <Button
            type="button"
            variant={destructive ? "destructive" : "primary"}
            size="sm"
            disabled={isPending}
            onClick={handleConfirmClick}
          >
            {resolvedConfirmText}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
