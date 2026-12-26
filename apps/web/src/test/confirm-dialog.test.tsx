import fs from "node:fs";
import path from "node:path";
import React from "react";
import ts from "typescript";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, renderHook, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import * as backendStatusHook from "@/hooks/use-backend-status";
import * as healthHook from "@/hooks/use-health";

const REPO_ROOT = path.resolve(import.meta.dirname, "../../../..");
const BANNED_DIALOG_NAMES = new Set(["confirm", "alert", "prompt"]);

function findNativeDialogCalls(filePath: string, sourceText: string): string[] {
  const kind = filePath.endsWith(".tsx") ? ts.ScriptKind.TSX : ts.ScriptKind.TS;
  const sourceFile = ts.createSourceFile(filePath, sourceText, ts.ScriptTarget.Latest, true, kind);
  const violations: string[] = [];

  const visit = (node: ts.Node) => {
    if (ts.isCallExpression(node)) {
      const expr = node.expression;
      let matchedName: string | null = null;

      if (ts.isIdentifier(expr) && BANNED_DIALOG_NAMES.has(expr.text)) {
        matchedName = expr.text;
      } else if (
        ts.isPropertyAccessExpression(expr) &&
        BANNED_DIALOG_NAMES.has(expr.name.text) &&
        ts.isIdentifier(expr.expression) &&
        (expr.expression.text === "window" || expr.expression.text === "globalThis")
      ) {
        matchedName = `${expr.expression.text}.${expr.name.text}`;
      }

      if (matchedName) {
        const pos = sourceFile.getLineAndCharacterOfPosition(node.getStart(sourceFile));
        violations.push(`${filePath}:${pos.line + 1}: forbidden native call ${matchedName}()`);
      }
    }
    ts.forEachChild(node, visit);
  };

  visit(sourceFile);
  return violations;
}

function collectNonTestWebFiles(dir: string, out: string[]): void {
  if (!fs.existsSync(dir)) return;
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      const normalized = full.replaceAll("\\", "/");
      if (normalized.endsWith("/src/test") || normalized.endsWith("/__tests__")) continue;
      collectNonTestWebFiles(full, out);
    } else if (entry.isFile() && /\.(ts|tsx)$/.test(entry.name) && !entry.name.includes(".test.")) {
      out.push(full);
    }
  }
}

describe("P3-41: accessible Radix ConfirmDialog", () => {
  it("renders title & description, focuses Cancel first when destructive, and returns focus to opener on close", async () => {
    const onConfirm = vi.fn();

    function Harness() {
      const [open, setOpen] = React.useState(false);
      return (
        <div>
          <button type="button" onClick={() => setOpen(true)}>
            Delete Item
          </button>
          <ConfirmDialog
            open={open}
            onOpenChange={setOpen}
            title="Delete Item Confirmation"
            description="This action cannot be undone."
            confirmLabel="Delete"
            cancelLabel="Keep Item"
            destructive
            onConfirm={onConfirm}
          />
        </div>
      );
    }

    render(<Harness />);
    const opener = screen.getByRole("button", { name: "Delete Item" });
    opener.focus();
    fireEvent.click(opener);

    const dialog = await screen.findByRole("alertdialog", { name: "Delete Item Confirmation" });
    expect(dialog).toHaveAccessibleDescription("This action cannot be undone.");

    const cancelBtn = screen.getByRole("button", { name: "Keep Item" });
    await waitFor(() => {
      expect(document.activeElement).toBe(cancelBtn);
    });

    fireEvent.click(cancelBtn);
    await waitFor(() => {
      expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
      expect(document.activeElement).toBe(opener);
    });
    expect(onConfirm).not.toHaveBeenCalled();
  });

  it("locks buttons, close control, Escape, and outside dismiss while isPending is true", () => {
    const onOpenChange = vi.fn();
    const onConfirm = vi.fn();

    render(
      <ConfirmDialog
        open
        onOpenChange={onOpenChange}
        title="Archive Policy"
        description="Archiving removes it from active search."
        confirmLabel="Archive"
        cancelLabel="Cancel"
        destructive
        isPending
        onConfirm={onConfirm}
      />
    );

    const cancelBtn = screen.getByRole("button", { name: "Cancel" });
    const confirmBtn = screen.getByRole("button", { name: "Archive..." });
    const closeBtn = screen.getByRole("button", { name: "Close confirmation dialog" });

    expect(cancelBtn).toBeDisabled();
    expect(confirmBtn).toBeDisabled();
    expect(closeBtn).toBeDisabled();

    fireEvent.keyDown(document.activeElement ?? document.body, { key: "Escape" });
    fireEvent.click(confirmBtn);
    fireEvent.click(cancelBtn);
    expect(onOpenChange).not.toHaveBeenCalled();
    expect(onConfirm).not.toHaveBeenCalled();
  });

  it("renders inline role='alert' error message inside the dialog body", () => {
    render(
      <ConfirmDialog
        open
        onOpenChange={vi.fn()}
        title="Disconnect Connector"
        description="Outbound jobs will pause."
        confirmLabel="Disconnect"
        destructive
        error="Server returned 500 while revoking token."
        onConfirm={vi.fn()}
      />
    );

    expect(screen.getByRole("alert")).toHaveTextContent(
      "Server returned 500 while revoking token."
    );
  });

  it("invokes onConfirm for non-destructive confirmations", () => {
    const onConfirm = vi.fn();
    render(
      <ConfirmDialog
        open
        onOpenChange={vi.fn()}
        title="Confirm Action"
        description="Proceed with update?"
        confirmLabel="Proceed"
        onConfirm={onConfirm}
      />
    );

    const dialog = screen.getByRole("dialog", { name: "Confirm Action" });
    expect(dialog).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Proceed" }));
    expect(onConfirm).toHaveBeenCalledTimes(1);
  });
});

describe("P3-41: static ban on native confirm/alert/prompt in web and ui source", () => {
  it("finds zero native window.confirm, confirm(), alert(), or prompt() calls outside tests", () => {
    const targets: string[] = [];
    collectNonTestWebFiles(path.join(REPO_ROOT, "apps/web/src"), targets);
    collectNonTestWebFiles(path.join(REPO_ROOT, "packages/ui/src"), targets);
    expect(targets.length).toBeGreaterThan(30);

    const violations: string[] = [];
    for (const fullPath of targets) {
      const rel = path.relative(REPO_ROOT, fullPath).replaceAll("\\", "/");
      const content = fs.readFileSync(fullPath, "utf8");
      violations.push(...findNativeDialogCalls(rel, content));
    }

    expect(violations).toEqual([]);
  });

  it("AST scanner catches real native calls while allowing prose strings like 'new alert(s)'", () => {
    expect(findNativeDialogCalls("sample.ts", "if (confirm('ok')) {}")).toHaveLength(1);
    expect(findNativeDialogCalls("sample.ts", "window.confirm('ok');")).toHaveLength(1);
    expect(findNativeDialogCalls("sample.ts", "globalThis.alert('oops');")).toHaveLength(1);
    expect(findNativeDialogCalls("sample.ts", "const v = prompt('name');")).toHaveLength(1);
    expect(
      findNativeDialogCalls("prose.tsx", "const msg = `Scan complete: 2 new alert(s) found.`;")
    ).toEqual([]);
  });
});

describe("P2-51: useBackendStatus handles degraded health truthfully", () => {
  it("reports isLive=false and isOffline=true when /health returns status='degraded'", () => {
    vi.spyOn(healthHook, "useHealthQuery").mockReturnValue({
      data: {
        status: "degraded",
        stage: "Stage 7 complete — Stage 8 next",
        environment: "test",
        version: "0.1.0",
        use_fake_integrations: true,
        database_connected: false,
        redis_connected: false,
        database: { connected: false, pgvector_enabled: false },
        models: { cheap: "c", strong: "s", embedding: "e" },
      },
      isError: false,
      isFetching: false,
      refetch: vi.fn(),
    } as unknown as ReturnType<typeof healthHook.useHealthQuery>);

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const wrapper = ({ children }: { children: React.ReactNode }) => (
      <QueryClientProvider client={qc}>{children}</QueryClientProvider>
    );

    const { result } = renderHook(() => backendStatusHook.useBackendStatus(), { wrapper });
    expect(result.current.status).toBe("offline");
    expect(result.current.isLive).toBe(false);
    expect(result.current.isOffline).toBe(true);
  });
});
