import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, renderHook, screen } from "@testing-library/react";
import * as formatModule from "@/lib/format";
import { detectScriptLang } from "@/lib/script-lang";
import { LangText } from "@/components/ui/lang-text";
import { useFormatters } from "@/hooks/use-formatters";
import * as currentUserHook from "@/hooks/use-current-user";

vi.mock("@/hooks/use-current-user");

describe("P3-21: tenant timezone, UI locale formatters & Urdu LangText markup", () => {
  it("removes legacy PKT-specific exports from format.ts", () => {
    expect("formatPKT" in formatModule).toBe(false);
    expect("formatPKTTime" in formatModule).toBe(false);
    expect("getTodayPKTDateString" in formatModule).toBe(false);
    expect("getPKTDaysUntil" in formatModule).toBe(false);
  });

  it("formats timestamps accurately across Asia/Karachi, America/New_York DST, and UTC", () => {
    const winterUtc = "2026-01-15T12:00:00Z";
    const summerUtc = "2026-07-15T12:00:00Z";

    expect(formatModule.formatDateTime(winterUtc, "Asia/Karachi", "en-GB")).toMatch(
      /17:00\s+(?:PKT|GMT\+5)/
    );
    expect(formatModule.formatDateTime(winterUtc, "America/New_York", "en-GB")).toMatch(
      /07:00\s+(?:EST|GMT-5)/
    );
    expect(formatModule.formatDateTime(summerUtc, "America/New_York", "en-GB")).toMatch(
      /08:00\s+(?:EDT|GMT-4)/
    );
    expect(formatModule.formatDateTime(winterUtc, "UTC", "en-GB")).toContain("12:00 UTC");
    expect(formatModule.formatDateTime(null, "UTC")).toBe("—");
    expect(formatModule.formatDateTime("not-a-date", "UTC")).toBe("—");
  });

  it("computes calendar day differences in the tenant timezone", () => {
    expect(formatModule.getTodayDateString("Asia/Karachi", new Date("2026-12-24T20:30:00Z"))).toBe(
      "2026-12-25"
    );
    expect(
      formatModule.getTodayDateString("America/New_York", new Date("2026-12-24T20:30:00Z"))
    ).toBe("2026-12-24");
    expect(formatModule.getDaysUntil("2026-12-30", "UTC", "2026-12-25")).toBe(5);
  });

  it("useFormatters defaults to UTC when unauthenticated and binds to tenant_timezone + ui_locale when loaded", () => {
    vi.spyOn(currentUserHook, "useCurrentUser").mockReturnValue({
      data: undefined,
      isLoading: false,
      isError: false,
      error: null,
    } as unknown as ReturnType<typeof currentUserHook.useCurrentUser>);

    const anon = renderHook(() => useFormatters());
    expect(anon.result.current.timeZone).toBe("UTC");
    expect(anon.result.current.locale).toBe("en-GB");
    expect(anon.result.current.formatDateTime("2026-11-20T10:00:00Z")).toContain("UTC");

    vi.spyOn(currentUserHook, "useCurrentUser").mockReturnValue({
      data: {
        user_id: "u1",
        clerk_user_id: "cu1",
        email: "owner@acme-tech.example",
        name: "Owner",
        tenant_id: "t1",
        clerk_org_id: "org_1",
        tenant_name: "Acme",
        role: "owner",
        is_hr_head: true,
        is_payroll_admin: false,
        permissions: ["owner"],
        tenant_timezone: "America/New_York",
        ui_locale: "ur",
      },
      isLoading: false,
      isError: false,
      error: null,
    } as unknown as ReturnType<typeof currentUserHook.useCurrentUser>);

    const authed = renderHook(() => useFormatters());
    expect(authed.result.current.timeZone).toBe("America/New_York");
    expect(authed.result.current.locale).toBe("ur-PK");
  });

  it("detectScriptLang and LangText apply lang=ur/en and dir=auto accurately", () => {
    expect(detectScriptLang("Annual Leave Policy")).toBe("en");
    expect(detectScriptLang("بیماری کی چھٹی")).toBe("ur");
    expect(detectScriptLang("Leave policy (چھٹی کی پالیسی)")).toBe("ur");
    expect(detectScriptLang("")).toBe("en");

    render(
      <div>
        <LangText as="p" text="بیماری کی چھٹی">
          بیماری کی چھٹی
        </LangText>
        <LangText as="span" text="Annual Leave Policy">
          Annual Leave Policy
        </LangText>
      </div>
    );

    const urduNode = screen.getByText("بیماری کی چھٹی");
    expect(urduNode).toHaveAttribute("lang", "ur");
    expect(urduNode).toHaveAttribute("dir", "auto");

    const enNode = screen.getByText("Annual Leave Policy");
    expect(enNode).toHaveAttribute("lang", "en");
    expect(enNode).toHaveAttribute("dir", "auto");
  });
});
