import { describe, expect, it } from "vitest";
import { transformSource } from "../../scripts/codemods/tokenize-colors.mjs";

const cls = (...parts: string[]) => parts.join("-");
const hexBg = (hex: string) => `${cls("bg", `[#${hex}]`)}`;
const hexText = (hex: string) => `${cls("text", `[#${hex}]`)}`;
const hexHoverBg = (hex: string) => `hover:${cls("bg", `[#${hex}]`)}`;
const rawWhiteBg = () => cls("bg", "white");
const rawWhiteText = () => cls("text", "white");
const rawSlateBorder = () => cls("border", "slate", "300");
const rawEmeraldBg = () => cls("bg", "emerald", "50");
const rawRoseText = () => cls("text", "rose", "700");
const legacyBorder = () => cls("border", "appBorder");
const legacyText = () => cls("text", "textSecondary");

describe("P2-26 tokenize-colors codemod", () => {
  it("rewrites primary CTAs, dark buttons, white cards, and preserves print: and non-color classes", () => {
    const input = [
      `export function Demo() {`,
      `  return (`,
      `    <div className="${rawWhiteBg()} print:${rawWhiteBg()} ${legacyBorder()} rounded-small p-4 shadow-card">`,
      `      <button className="${hexBg("2A5BDB")} ${rawWhiteText()} ${hexHoverBg("102C54")} rounded-small px-3">Save</button>`,
      `      <button className="${hexBg("102C54")} ${rawWhiteText()} ${hexHoverBg("2A5BDB")} rounded-medium">Alt</button>`,
      `      <input className="${rawSlateBorder()} focus:${cls("border", "[#" + "2A5BDB]")} focus:${cls("ring", "[#" + "2A5BDB]")}/20" />`,
      `      <span className="${rawEmeraldBg()} ${rawRoseText()} ${legacyText()} ${hexText("102C54")}">Info</span>`,
      `    </div>`,
      `  );`,
      `}`,
    ].join("\n");

    const first = transformSource(input, "apps/web/src/components/demo.tsx");
    expect(first.unmapped).toEqual([]);
    expect(first.code).toContain(
      `bg-card print:${rawWhiteBg()} border-border rounded-small p-4 shadow-card`
    );
    expect(first.code).toContain(
      "bg-primary text-primary-foreground hover:bg-primary-hover rounded-small px-3"
    );
    expect(first.code).toContain(
      "bg-sidebar text-sidebar-foreground hover:bg-primary hover:text-primary-foreground rounded-medium"
    );
    expect(first.code).toContain("border-input focus:border-primary focus:ring-ring/20");
    expect(first.code).toContain(
      "bg-success/10 text-destructive text-muted-foreground text-foreground"
    );

    // Idempotence check
    const second = transformSource(first.code, "apps/web/src/components/demo.tsx");
    expect(second.code).toBe(first.code);
    expect(second.replacements).toBe(0);
    expect(second.unmapped).toEqual([]);
  });

  it("preserves opacity modifiers, file: variants, and non-className identifiers/strings", () => {
    const input = [
      `const url = "https://example.com/${hexText("2A5BDB")}";`,
      `export function FileDemo() {`,
      `  return (`,
      `    <input`,
      `      className="file:rounded-small file:${hexBg("2A5BDB")}/10 file:${hexText("2A5BDB")} hover:file:${hexBg("2A5BDB")}/20"`,
      `    />`,
      `  );`,
      `}`,
    ].join("\n");

    const result = transformSource(input, "apps/web/src/components/file-demo.tsx");
    expect(result.unmapped).toEqual([]);
    expect(result.code).toContain(`const url = "https://example.com/${hexText("2A5BDB")}";`);
    expect(result.code).toContain(
      "file:rounded-small file:bg-primary/10 file:text-primary hover:file:bg-primary/20"
    );
  });

  it("rejects unmapped hardcoded hex or palette classes instead of silently passing", () => {
    const unmappedToken = cls("bg", "fuchsia", "400");
    const input = `export const Bad = () => <div className="${unmappedToken}" />;`;

    const result = transformSource(input, "apps/web/src/components/bad.tsx");
    expect(result.unmapped.length).toBeGreaterThan(0);
    expect(result.unmapped[0].token).toBe(unmappedToken);
  });
});
