"use client";

import React, { useState } from "react";
import Link from "next/link";
import { BookOpen, ChevronDown, ChevronUp, ExternalLink } from "lucide-react";
import type { CitationItem } from "@agentic-hr/contracts";
import { LangText } from "@/components/ui/lang-text";

interface CitationChipsProps {
  citations: CitationItem[];
}

export function CitationChips({ citations }: CitationChipsProps) {
  const [showSnippets, setShowSnippets] = useState(false);

  if (!citations || citations.length === 0) {
    return null;
  }

  return (
    <div className="mt-3 space-y-2 border-t border-border/70 pt-2.5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="text-[11px] font-semibold text-foreground inline-flex items-center gap-1">
          <BookOpen className="h-3.5 w-3.5 text-primary" aria-hidden="true" />
          Verified Sources ({citations.length})
        </span>
        <button
          type="button"
          onClick={() => setShowSnippets((prev) => !prev)}
          className="text-[11px] font-medium text-primary hover:underline inline-flex items-center gap-0.5"
        >
          {showSnippets ? (
            <>
              Hide snippets
              <ChevronUp className="h-3 w-3" aria-hidden="true" />
            </>
          ) : (
            <>
              Show snippets
              <ChevronDown className="h-3 w-3" aria-hidden="true" />
            </>
          )}
        </button>
      </div>

      <div className="flex flex-wrap gap-1.5">
        {citations.map((cit, idx) => {
          const pageLabel = cit.page ?? 1;
          const pageQuery = encodeURIComponent(String(pageLabel));
          const chunkQuery = encodeURIComponent(cit.chunk_id);
          const href = `/policies/${cit.document_id}/preview?page=${pageQuery}&chunk=${chunkQuery}`;

          return (
            <Link
              key={`${cit.chunk_id}-${idx}`}
              href={href}
              title={cit.snippet}
              className="inline-flex items-center gap-1.5 rounded-full border border-primary/30 bg-info/10 px-2.5 py-1 text-[11px] font-medium text-foreground hover:border-primary hover:bg-info/15 transition-colors"
            >
              <span>
                <LangText>{cit.title}</LangText> &middot; v{cit.version} &middot; p.{pageLabel}
              </span>
              <ExternalLink className="h-3 w-3 text-primary" aria-hidden="true" />
            </Link>
          );
        })}
      </div>

      {showSnippets && (
        <div className="space-y-1.5 rounded-small border border-border bg-background p-2.5">
          {citations.map((cit, idx) => (
            <div key={`snippet-${cit.chunk_id}-${idx}`} className="text-[11px] space-y-0.5">
              <p className="font-semibold text-foreground">
                <LangText>{cit.title}</LangText> (v{cit.version}
                {cit.section ? ` · ${cit.section}` : ""})
              </p>
              <LangText as="p" className="text-muted-foreground leading-relaxed">
                {cit.snippet}
              </LangText>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
