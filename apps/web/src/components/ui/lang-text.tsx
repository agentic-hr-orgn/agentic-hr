import React from "react";
import { detectScriptLang } from "@/lib/script-lang";

export type LangTextElement = "span" | "p" | "div" | "h1" | "h2" | "h3";

export interface LangTextProps {
  as?: LangTextElement;
  text?: string | null;
  children?: React.ReactNode;
  className?: string;
}

function extractTextContent(node: React.ReactNode): string {
  if (typeof node === "string" || typeof node === "number") {
    return String(node);
  }
  if (Array.isArray(node)) {
    return node.map(extractTextContent).join(" ");
  }
  return "";
}

/**
 * Wraps potentially bilingual (English / Urdu script) text with deterministic
 * `lang="ur" | "en"` and `dir="auto"` without mutating `<html lang="en">`.
 */
export function LangText({ as: Tag = "span", text, children, className }: LangTextProps) {
  const resolvedText = text ?? extractTextContent(children);
  const lang = detectScriptLang(resolvedText);

  return (
    <Tag lang={lang} dir="auto" className={className}>
      {children !== undefined ? children : text}
    </Tag>
  );
}
