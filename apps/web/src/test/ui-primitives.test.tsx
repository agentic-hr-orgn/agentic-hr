import React from "react";
import postcss from "postcss";
import tailwindcss from "tailwindcss";
import { describe, expect, it } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { useForm } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { z } from "zod";
import tailwindConfig from "../../tailwind.config";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardDescription,
  CardFooter,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Checkbox } from "@/components/ui/checkbox";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import {
  Field,
  FieldControl,
  FieldDescription,
  FieldError,
  FieldLabel,
} from "@/components/ui/field";
import {
  Form,
  FormControl,
  FormDescription,
  FormField,
  FormItem,
  FormLabel,
  FormMessage,
} from "@/components/ui/form";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { Select } from "@/components/ui/select";
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
  SheetTrigger,
} from "@/components/ui/sheet";
import { Skeleton } from "@/components/ui/skeleton";
import { Textarea } from "@/components/ui/textarea";

const sampleSchema = z.object({
  fullName: z.string().min(2, "Full name must be at least 2 characters"),
});

function SampleFormHarness() {
  const form = useForm<z.infer<typeof sampleSchema>>({
    resolver: zodResolver(sampleSchema),
    defaultValues: { fullName: "" },
  });
  return (
    <Form {...form}>
      <form onSubmit={form.handleSubmit(() => {})}>
        <FormField
          control={form.control}
          name="fullName"
          render={({ field }) => (
            <FormItem>
              <FormLabel>Full Name</FormLabel>
              <FormControl>
                <Input placeholder="Enter name" {...field} />
              </FormControl>
              <FormDescription>Your legal name on record.</FormDescription>
              <FormMessage />
            </FormItem>
          )}
        />
        <Button type="submit">Submit Form</Button>
      </form>
    </Form>
  );
}

describe("P2-26 UI primitives, Radix accessibility & Tailwind HSL alpha compilation", () => {
  it("compiles bg-primary/10 to hsl(var(--primary) / 0.1) via real PostCSS + Tailwind 3.4", async () => {
    const result = await postcss([
      tailwindcss({
        ...tailwindConfig,
        content: [
          {
            raw: '<div class="bg-primary/10 border-primary/30 text-destructive bg-success/10 text-warning"></div>',
            extension: "html",
          },
        ],
      }),
    ]).process("@tailwind utilities;", { from: undefined });

    expect(result.css).toContain(".bg-primary\\/10");
    expect(result.css).toContain("hsl(var(--primary) / 0.1)");
    expect(result.css).toContain("hsl(var(--primary) / 0.3)");
    expect(result.css).toContain("hsl(var(--success) / 0.1)");
  });

  it("preserves backward-compatible Button variants/sizes, asChild, and all 7 Badge variants", () => {
    render(
      <div>
        <Button>Default Primary</Button>
        <Button variant="primary" size="md">
          Legacy Primary
        </Button>
        <Button variant="destructive" size="sm">
          Delete
        </Button>
        <Button asChild variant="outline">
          <a href="/employees">Go Employees</a>
        </Button>
        <Badge variant="primary">Primary</Badge>
        <Badge variant="secondary">Secondary</Badge>
        <Badge variant="success">Success</Badge>
        <Badge variant="warning">Warning</Badge>
        <Badge variant="destructive">Destructive</Badge>
        <Badge variant="info">Info</Badge>
        <Badge variant="outline">Outline</Badge>
      </div>
    );

    const legacyBtn = screen.getByRole("button", { name: "Legacy Primary" });
    expect(legacyBtn.className).toContain("bg-primary");
    expect(legacyBtn.className).toContain("text-primary-foreground");

    const linkBtn = screen.getByRole("link", { name: "Go Employees" });
    expect(linkBtn).toHaveAttribute("href", "/employees");
    expect(linkBtn.className).toContain("border-border");

    expect(screen.getByText("Primary").className).toContain("bg-primary/10");
    expect(screen.getByText("Success").className).toContain("bg-success/10");
    expect(screen.getByText("Warning").className).toContain("bg-warning/10");
    expect(screen.getByText("Destructive").className).toContain("bg-destructive/10");
    expect(screen.getByText("Info").className).toContain("bg-info/10");
  });

  it("Dialog opens with role=dialog, moves focus inside, closes on Escape, and restores focus to trigger", async () => {
    render(
      <Dialog>
        <DialogTrigger asChild>
          <Button>Open Modal</Button>
        </DialogTrigger>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>Confirm Action</DialogTitle>
            <DialogDescription>This action updates the record.</DialogDescription>
          </DialogHeader>
          <Input aria-label="Confirmation note" />
        </DialogContent>
      </Dialog>
    );

    const trigger = screen.getByRole("button", { name: "Open Modal" });
    trigger.focus();
    fireEvent.click(trigger);

    const dialog = screen.getByRole("dialog");
    expect(dialog).toBeInTheDocument();
    expect(dialog.contains(document.activeElement)).toBe(true);

    fireEvent.keyDown(dialog, { key: "Escape" });
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    await waitFor(() => {
      expect(document.activeElement).toBe(trigger);
    });
  });

  it("renders Card, Alert, Sheet, Popover, Checkbox, Select, Textarea, Skeleton, Field, and Label cleanly", () => {
    render(
      <div>
        <Card>
          <CardHeader>
            <CardTitle>Summary</CardTitle>
            <CardDescription>Overview metrics</CardDescription>
          </CardHeader>
          <CardContent>
            <Alert variant="warning">
              <AlertTitle>Heads Up</AlertTitle>
              <AlertDescription>Check before locking.</AlertDescription>
            </Alert>
            <Field>
              <FieldLabel htmlFor="role-select">Role</FieldLabel>
              <Select id="role-select" defaultValue="employee">
                <option value="employee">Employee</option>
                <option value="manager">Manager</option>
              </Select>
              <FieldDescription>Assigned role tier.</FieldDescription>
              <FieldError>Required</FieldError>
            </Field>
            <Field>
              <FieldLabel>Urgent Field</FieldLabel>
              <FieldControl>
                <Input aria-label="Urgent input" />
              </FieldControl>
              <FieldError announce="assertive">Immediate error</FieldError>
            </Field>
            <div className="flex items-center gap-2">
              <Checkbox id="terms" />
              <Label htmlFor="terms">Accept policy</Label>
            </div>
            <Textarea aria-label="Notes" dir="auto" />
            <Skeleton className="h-4 w-24" data-testid="skel" />
          </CardContent>
          <CardFooter>Footer</CardFooter>
        </Card>
        <Sheet>
          <SheetTrigger asChild>
            <Button>Open Sheet</Button>
          </SheetTrigger>
          <SheetContent>
            <SheetHeader>
              <SheetTitle>Drawer Title</SheetTitle>
              <SheetDescription>Drawer details</SheetDescription>
            </SheetHeader>
          </SheetContent>
        </Sheet>
        <Popover>
          <PopoverTrigger asChild>
            <Button>Open Popover</Button>
          </PopoverTrigger>
          <PopoverContent>Popover Body</PopoverContent>
        </Popover>
      </div>
    );

    const alerts = screen.getAllByRole("alert");
    expect(alerts).toHaveLength(2);
    expect(alerts[0]).toHaveTextContent("Check before locking.");
    expect(alerts[1]).toHaveTextContent("Immediate error");
    const politeErr = screen.getByText("Required");
    expect(politeErr).toHaveAttribute("aria-live", "polite");
    expect(politeErr).not.toHaveAttribute("role", "alert");
    expect(screen.getByTestId("skel").className).toContain("bg-muted");

    const checkbox = screen.getByRole("checkbox", { name: "Accept policy" });
    expect(checkbox).toHaveAttribute("aria-checked", "false");
    fireEvent.click(checkbox);
    expect(checkbox).toHaveAttribute("aria-checked", "true");

    fireEvent.click(screen.getByRole("button", { name: "Open Sheet" }));
    expect(screen.getByText("Drawer Title")).toBeInTheDocument();
  });

  it("wires react-hook-form + zod FormField errors to aria-invalid and aria-describedby", async () => {
    render(<SampleFormHarness />);

    fireEvent.click(screen.getByRole("button", { name: "Submit Form" }));

    const errorEl = await screen.findByText("Full name must be at least 2 characters");
    const input = screen.getByLabelText("Full Name");
    expect(input).toHaveAttribute("aria-invalid", "true");
    expect(input.getAttribute("aria-describedby")).toContain(errorEl.id);
  });
});
