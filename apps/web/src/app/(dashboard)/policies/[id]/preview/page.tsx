"use client";

import React, { Suspense, useCallback, useEffect, useId, useRef, useState } from "react";
import Link from "next/link";
import { useParams, useSearchParams } from "next/navigation";
import {
  AlertTriangle,
  ArrowLeft,
  BookmarkCheck,
  CheckCircle2,
  Edit3,
  FileText,
  Info,
  RefreshCw,
  Save,
  Send,
  ShieldAlert,
  XCircle,
} from "lucide-react";
import type { PolicyChunkPreviewItem, PolicyPagePreviewItem } from "@agentic-hr/contracts";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { CharacterCounter } from "@/components/ui/character-counter";
import { Checkbox } from "@/components/ui/checkbox";
import { ErrorSummary, type ErrorSummaryItem } from "@/components/ui/error-summary";
import { Field, FieldControl, FieldError, FieldLabel } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { LangText } from "@/components/ui/lang-text";
import { OfflineBanner } from "@/components/ui/offline-banner";
import { StatePanel } from "@/components/ui/state-panel";
import { Textarea } from "@/components/ui/textarea";
import {
  IngestionStatusBadge,
  LifecycleStatusBadge,
  VisibilityBadge,
  canManagePolicies,
  formatBytes,
  formatDocType,
  formatLanguageLabel,
} from "@/components/policies/policy-status-badges";
import { useBackendStatus } from "@/hooks/use-backend-status";
import { useCurrentUser } from "@/hooks/use-current-user";
import { useFormatters } from "@/hooks/use-formatters";
import { useHydrated } from "@/hooks/use-hydrated";
import {
  useFixPolicyChunk,
  useFixPolicyPage,
  usePolicyPreview,
  usePublishPolicy,
  useReingestPolicy,
} from "@/hooks/use-policies";
import { describeApiError, formatApiErrorMessage } from "@/lib/api-errors";
import { ApiHttpError, isAbortError, isOfflineError } from "@/lib/api-request";
import {
  countCodePoints,
  MAX_POLICY_CHUNK_TEXT_CHARS,
  MAX_POLICY_PAGE_TEXT_CHARS,
  MAX_POLICY_SECTION_PATH_CHARS,
} from "@/lib/limits";
import { useToastStore } from "@/stores/toast-store";

function PolicyPreviewContent() {
  const params = useParams();
  const searchParams = useSearchParams();
  const policyId = typeof params?.id === "string" ? params.id : "";

  const citedPageRaw = searchParams.get("page");
  const parsedCitedPage = citedPageRaw ? Number.parseInt(citedPageRaw, 10) : Number.NaN;
  const citedPageNumber =
    Number.isFinite(parsedCitedPage) && parsedCitedPage > 0 ? parsedCitedPage : null;
  const citedChunkId = (searchParams.get("chunk") ?? "").trim() || null;

  const sectionInputId = useId();
  const chunkTextInputId = useId();
  const markReviewedId = useId();
  const pageTextInputId = useId();

  const hydrated = useHydrated();
  const { data: currentUser } = useCurrentUser();
  const canManage = hydrated && canManagePolicies(currentUser);

  const { formatDateTime } = useFormatters();
  const {
    isOffline: isBackendOffline,
    refetch: refetchHealth,
    isFetching: isHealthFetching,
  } = useBackendStatus();

  const {
    data: preview,
    isLoading,
    error: previewError,
    refetch: refetchPreview,
    isFetching: isPreviewFetching,
  } = usePolicyPreview(policyId);

  const fixPage = useFixPolicyPage(policyId);
  const fixChunk = useFixPolicyChunk(policyId);
  const publishPolicy = usePublishPolicy();
  const reingestPolicy = useReingestPolicy();
  const pushToast = useToastStore((s) => s.pushToast);

  const [editingPageNumber, setEditingPageNumber] = useState<number | null>(null);
  const [pageDraftText, setPageDraftText] = useState("");
  const [editingChunkId, setEditingChunkId] = useState<string | null>(null);
  const [chunkDraftText, setChunkDraftText] = useState("");
  const [chunkDraftSection, setChunkDraftSection] = useState("");
  const [chunkMarkReviewed, setChunkMarkReviewed] = useState(false);
  const [pageError, setPageError] = useState<string | null>(null);
  const [pageSubmitAttempt, setPageSubmitAttempt] = useState(0);
  const [chunkSectionError, setChunkSectionError] = useState<string | null>(null);
  const [chunkTextError, setChunkTextError] = useState<string | null>(null);
  const [chunkSubmitAttempt, setChunkSubmitAttempt] = useState(0);
  const [actionError, setActionError] = useState<string | null>(null);
  const [citationBannerDismissed, setCitationBannerDismissed] = useState(false);
  const scrolledCitationKeyRef = useRef<string | null>(null);

  const isOffline = hydrated && (isBackendOffline || isOfflineError(previewError));
  const liveHttpError =
    hydrated && previewError && !isOfflineError(previewError) && !isAbortError(previewError)
      ? formatApiErrorMessage(previewError, "Failed to load policy preview.")
      : null;
  const displayedError = actionError || liveHttpError;

  const openPageEditor = (page: PolicyPagePreviewItem) => {
    setActionError(null);
    setPageError(null);
    setEditingPageNumber(page.page_number);
    setPageDraftText(page.cleaned_text || "");
  };

  const openChunkEditor = (chunk: PolicyChunkPreviewItem) => {
    setActionError(null);
    setChunkSectionError(null);
    setChunkTextError(null);
    setEditingChunkId(chunk.id);
    setChunkDraftText(chunk.text);
    setChunkDraftSection(chunk.section_path);
    setChunkMarkReviewed(false);
  };

  const handleSavePageFix = async (e: React.FormEvent, pageNumber: number) => {
    e.preventDefault();
    if (!canManage || fixPage.isPending || isOffline) return;
    const len = countCodePoints(pageDraftText);
    if (!pageDraftText.trim()) {
      setPageError(`Page ${pageNumber} repaired text cannot be blank.`);
      setPageSubmitAttempt((c) => c + 1);
      return;
    }
    if (len > MAX_POLICY_PAGE_TEXT_CHARS) {
      setPageError(
        `Page text must be at most ${MAX_POLICY_PAGE_TEXT_CHARS.toLocaleString("en-US")} characters.`
      );
      setPageSubmitAttempt((c) => c + 1);
      return;
    }

    setPageError(null);
    setActionError(null);
    try {
      const updated = await fixPage.mutateAsync({
        pageNumber,
        payload: { cleaned_text: pageDraftText },
      });
      setEditingPageNumber(null);
      pushToast({
        variant: "success",
        title: `Page ${pageNumber} updated`,
        description: `Document re-indexed — status is now '${updated.ingestion_status}'.`,
      });
    } catch (err: unknown) {
      if (isAbortError(err)) return;
      const message = formatApiErrorMessage(err, "Failed to save repaired page text.");
      setActionError(message);
      pushToast({ variant: "error", title: "Page repair failed", description: message });
    }
  };

  const handleSaveChunkEdit = async (e: React.FormEvent, chunkId: string) => {
    e.preventDefault();
    if (!canManage || fixChunk.isPending || isOffline) return;
    let hasError = false;

    const sectionLen = countCodePoints(chunkDraftSection.trim());
    if (sectionLen > MAX_POLICY_SECTION_PATH_CHARS) {
      setChunkSectionError(
        `Section path must be at most ${MAX_POLICY_SECTION_PATH_CHARS.toLocaleString("en-US")} characters.`
      );
      hasError = true;
    } else {
      setChunkSectionError(null);
    }

    if (!chunkDraftText.trim()) {
      setChunkTextError("Chunk text cannot be empty.");
      hasError = true;
    } else if (countCodePoints(chunkDraftText) > MAX_POLICY_CHUNK_TEXT_CHARS) {
      setChunkTextError(
        `Chunk text must be at most ${MAX_POLICY_CHUNK_TEXT_CHARS.toLocaleString("en-US")} characters.`
      );
      hasError = true;
    } else {
      setChunkTextError(null);
    }

    if (hasError) {
      setChunkSubmitAttempt((c) => c + 1);
      return;
    }

    setActionError(null);
    try {
      await fixChunk.mutateAsync({
        chunkId,
        payload: {
          text: chunkDraftText,
          section_path: chunkDraftSection.trim() || null,
          mark_reviewed: chunkMarkReviewed,
        },
      });
      setEditingChunkId(null);
      pushToast({
        variant: "success",
        title: "Section chunk updated",
        description: "Updated text normalized and re-embedded cleanly in pgvector.",
      });
    } catch (err: unknown) {
      if (isAbortError(err)) return;
      const message = formatApiErrorMessage(err, "Failed to save chunk edit.");
      setActionError(message);
      pushToast({ variant: "error", title: "Chunk edit failed", description: message });
    }
  };

  const handlePublish = async () => {
    if (!preview || !canManage || publishPolicy.isPending || isOffline) return;
    setActionError(null);
    try {
      await publishPolicy.mutateAsync({
        policyId: preview.document.id,
        payload: { approver_role: "owner" },
      });
      pushToast({
        variant: "success",
        title: "Submitted for Publish Approval",
        description: `'${preview.document.title}' (v${preview.document.version ?? 1}) is pending review in Approvals Inbox.`,
        actionLabel: "Open Approvals Inbox",
        actionHref: "/approvals",
      });
    } catch (err: unknown) {
      if (isAbortError(err)) return;
      const message = formatApiErrorMessage(err, "Failed to submit policy for publish approval.");
      setActionError(message);
      pushToast({ variant: "error", title: "Publish request failed", description: message });
    }
  };

  const handleReingest = async () => {
    if (!preview || !canManage || reingestPolicy.isPending || isOffline) return;
    setActionError(null);
    try {
      const updated = await reingestPolicy.mutateAsync(preview.document.id);
      pushToast({
        variant: "success",
        title: "Policy re-ingestion triggered",
        description: `Ingestion status is now '${updated.ingestion_status}'.`,
      });
    } catch (err: unknown) {
      if (isAbortError(err)) return;
      const message = formatApiErrorMessage(err, "Failed to trigger re-ingestion.");
      setActionError(message);
      pushToast({ variant: "error", title: "Re-ingest failed", description: message });
    }
  };

  const effectivePreview = hydrated ? preview : undefined;
  const doc = effectivePreview?.document;
  const pages = effectivePreview?.pages ?? [];
  const chunks = effectivePreview?.chunks ?? [];
  const lifecycle = (doc?.lifecycle_status ?? "draft").toLowerCase();
  const isDraft = lifecycle === "draft";
  const canPublish = Boolean(
    doc && canManage && doc.ingestion_status === "indexed" && isDraft && !isOffline
  );

  const citedChunk = citedChunkId ? chunks.find((c) => c.id === citedChunkId) : undefined;
  const hasCitationDeepLink = citedPageNumber !== null || Boolean(citedChunkId);

  const scrollToCitedSource = useCallback(() => {
    if (typeof document === "undefined") return false;
    const target =
      (citedChunkId ? document.getElementById(`policy-chunk-${citedChunkId}`) : null) ??
      (citedPageNumber !== null ? document.getElementById(`policy-page-${citedPageNumber}`) : null);
    if (!target || typeof target.scrollIntoView !== "function") return false;
    target.scrollIntoView({ behavior: "smooth", block: "center" });
    return true;
  }, [citedChunkId, citedPageNumber]);

  useEffect(() => {
    if (!hydrated || !effectivePreview || !hasCitationDeepLink) return;
    const key = `${policyId}:${citedPageNumber ?? ""}:${citedChunkId ?? ""}`;
    if (scrolledCitationKeyRef.current === key) return;
    if (scrollToCitedSource()) {
      scrolledCitationKeyRef.current = key;
    }
  }, [
    hydrated,
    effectivePreview,
    hasCitationDeepLink,
    policyId,
    citedPageNumber,
    citedChunkId,
    scrollToCitedSource,
  ]);

  return (
    <div className="space-y-6 bg-background pb-10">
      {/* Top Breadcrumb */}
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-border pb-4">
        <div className="flex items-center gap-2 text-xs">
          <Link
            href="/policies"
            className="text-muted-foreground hover:text-primary inline-flex items-center gap-1 font-semibold transition-colors"
          >
            <ArrowLeft className="h-3.5 w-3.5" aria-hidden="true" />
            Back to Policy Library
          </Link>
          <span className="text-muted-foreground">/</span>
          <span className="font-semibold text-foreground">Preview &amp; Fix</span>
        </div>
        <Badge variant="outline">Stage 5 Policy Inspection</Badge>
      </div>

      {isOffline && (
        <OfflineBanner
          message="FastAPI backend is offline. Previewing and editing policy content requires an active backend connection."
          onRetry={() => {
            refetchHealth();
            refetchPreview();
          }}
          isRetrying={isHealthFetching || (hydrated && isPreviewFetching)}
        />
      )}

      {displayedError && (
        <div
          role="alert"
          className="flex items-center justify-between gap-2 rounded-medium border border-destructive/30 bg-destructive/10 px-4 py-3 text-xs text-destructive"
        >
          <div className="flex items-center gap-2">
            <XCircle className="h-4 w-4 text-destructive shrink-0" aria-hidden="true" />
            <span className="font-medium">{displayedError}</span>
          </div>
          {actionError && (
            <button
              type="button"
              onClick={() => setActionError(null)}
              aria-label="Dismiss error"
              className="font-bold text-destructive hover:text-destructive px-1"
            >
              &times;
            </button>
          )}
        </div>
      )}

      {hydrated && doc && hasCitationDeepLink && !citationBannerDismissed && (
        <div
          role="region"
          aria-label="Cited policy source highlight"
          className="flex flex-wrap items-center justify-between gap-3 rounded-medium border border-primary/40 bg-info/10 px-4 py-3 text-xs text-foreground"
        >
          <div className="flex items-center gap-2.5 min-w-0">
            <BookmarkCheck className="h-4 w-4 text-primary shrink-0" aria-hidden="true" />
            <div className="min-w-0">
              <p className="font-semibold text-foreground">Cited Policy Source Highlighted</p>
              <p className="text-[11px] text-muted-foreground truncate">
                {citedPageNumber !== null ? `Page ${citedPageNumber}` : "Matched passage"}
                {citedChunk?.section_path ? ` • ${citedChunk.section_path}` : ""}
              </p>
            </div>
          </div>
          <div className="flex items-center gap-2">
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={() => scrollToCitedSource()}
              className="text-xs border-primary text-primary hover:bg-info/15"
            >
              Jump to Cited Source
            </Button>
            <button
              type="button"
              onClick={() => setCitationBannerDismissed(true)}
              aria-label="Dismiss cited source banner"
              className="px-1.5 text-sm font-bold text-foreground hover:text-primary"
            >
              &times;
            </button>
          </div>
        </div>
      )}

      {!hydrated || isLoading ? (
        <Card className="border border-border bg-card">
          <CardContent
            role="status"
            aria-live="polite"
            aria-busy="true"
            className="py-12 text-center text-xs text-muted-foreground"
          >
            Loading extracted policy pages and chunks...
          </CardContent>
        </Card>
      ) : !doc ? (
        isOffline ? (
          <StatePanel
            variant="offline"
            title="Can't load policy preview"
            actionLabel="Retry"
            onAction={() => {
              refetchHealth();
              refetchPreview();
            }}
            actionLoading={isHealthFetching || isPreviewFetching}
          />
        ) : previewError ? (
          (() => {
            const desc = describeApiError(previewError, "Policy document preview is unavailable.");
            return (
              <StatePanel
                variant="http_error"
                title={desc.title}
                description={desc.action ? `${desc.message} ${desc.action}` : desc.message}
                statusCode={previewError instanceof ApiHttpError ? previewError.status : undefined}
                errorCode={desc.code ?? undefined}
                actionLabel="Retry"
                onAction={() => refetchPreview()}
                actionLoading={isPreviewFetching}
              />
            );
          })()
        ) : (
          <Card className="border border-border bg-card">
            <CardContent className="py-10 text-center space-y-3">
              <p className="text-xs font-semibold text-foreground">
                Policy document preview is unavailable.
              </p>
              <Link href="/policies">
                <Button variant="outline" size="sm">
                  Return to Policy Library
                </Button>
              </Link>
            </CardContent>
          </Card>
        )
      ) : (
        <>
          {/* Document Header & Publish Gate */}
          <Card className="border border-border bg-card shadow-sm">
            <CardHeader>
              <div className="flex flex-col lg:flex-row lg:items-start justify-between gap-4">
                <div className="space-y-2">
                  <div className="flex flex-wrap items-center gap-2">
                    <FileText className="h-5 w-5 text-primary" aria-hidden="true" />
                    <h1 className="text-xl font-bold text-foreground">
                      <LangText>{doc.title}</LangText>
                    </h1>
                    <Badge variant="outline" className="font-mono text-xs">
                      v{doc.version ?? 1}
                    </Badge>
                    <Badge variant="secondary">{formatDocType(doc.doc_type)}</Badge>
                    <VisibilityBadge visibility={doc.visibility} />
                  </div>
                  <div className="flex flex-wrap items-center gap-2">
                    <IngestionStatusBadge
                      status={doc.ingestion_status}
                      progressPct={doc.progress_pct}
                      progressStage={doc.progress_stage}
                    />
                    <LifecycleStatusBadge status={lifecycle} />
                    {doc.has_prompt_injection_warning && (
                      <span className="inline-flex items-center gap-1 rounded-full border border-warning/30 bg-warning/10 px-2.5 py-0.5 text-[11px] font-semibold text-warning">
                        <ShieldAlert className="h-3 w-3" aria-hidden="true" />
                        Prompt-Injection Warning
                      </span>
                    )}
                  </div>
                  <p className="text-xs text-muted-foreground">
                    {doc.file_name} • {formatBytes(doc.size_bytes)} • Pages: {doc.page_count} •
                    Source: <span className="font-mono">{doc.source}</span> • Effective Date:{" "}
                    {doc.effective_date || "Immediate"} • Updated {formatDateTime(doc.updated_at)}
                  </p>
                </div>

                {canManage && (
                  <div className="flex flex-col items-start lg:items-end gap-2 shrink-0">
                    <div className="flex flex-wrap items-center gap-2">
                      {lifecycle !== "archived" && lifecycle !== "superseded" && (
                        <Button
                          type="button"
                          variant="outline"
                          size="sm"
                          disabled={reingestPolicy.isPending || isOffline}
                          onClick={() => void handleReingest()}
                          className="text-xs inline-flex items-center gap-1.5"
                        >
                          <RefreshCw
                            className={`h-3.5 w-3.5 ${
                              reingestPolicy.isPending ? "animate-spin" : ""
                            }`}
                            aria-hidden="true"
                          />
                          {reingestPolicy.isPending ? "Re-ingesting..." : "Re-ingest"}
                        </Button>
                      )}

                      <Button
                        type="button"
                        disabled={!canPublish || publishPolicy.isPending}
                        onClick={() => void handlePublish()}
                        className="bg-primary text-primary-foreground hover:bg-primary-hover disabled:bg-primary/40 text-xs inline-flex items-center gap-1.5"
                      >
                        <Send className="h-3.5 w-3.5" aria-hidden="true" />
                        {publishPolicy.isPending
                          ? "Submitting Approval..."
                          : "Submit for Publish Approval"}
                      </Button>
                    </div>

                    {!canPublish && (
                      <p className="text-[11px] text-muted-foreground max-w-sm lg:text-right">
                        {lifecycle === "review" ? (
                          <>
                            Pending Stage 2 approval.{" "}
                            <Link
                              href="/approvals"
                              className="text-primary font-semibold underline"
                            >
                              Open Approvals Inbox
                            </Link>
                          </>
                        ) : lifecycle === "active" ? (
                          "This version is Active and live in bilingual policy search."
                        ) : lifecycle === "superseded" || lifecycle === "archived" ? (
                          `This ${lifecycle} version cannot be submitted for publishing.`
                        ) : (
                          "Fix any low-confidence OCR pages and ensure indexing finishes before publishing."
                        )}
                      </p>
                    )}
                  </div>
                )}
              </div>
            </CardHeader>

            {!isDraft && (
              <CardContent className="pt-0">
                <div className="flex items-center gap-2 rounded-small border border-border bg-background px-3.5 py-2.5 text-xs text-foreground">
                  <Info className="h-4 w-4 text-primary shrink-0" aria-hidden="true" />
                  <span>
                    Published, in-review, superseded, and archived versions are immutable. Upload a
                    new file with the same title to create an editable draft v
                    {(doc.version ?? 1) + 1}.
                  </span>
                </div>
              </CardContent>
            )}
          </Card>

          {/* Pages & OCR Review Panel */}
          <Card className="border border-border bg-card shadow-sm">
            <CardHeader>
              <CardTitle className="text-base text-foreground">
                Extracted Pages &amp; OCR Review ({pages.length})
              </CardTitle>
              <CardDescription className="text-xs">
                Inspect per-page extraction quality scores. Pages flagged{" "}
                <code>Needs OCR / Manual Fix</code> can be repaired inline to clear review holds.
              </CardDescription>
            </CardHeader>
            <CardContent className="space-y-4">
              {pages.length === 0 ? (
                <p className="text-xs text-muted-foreground">
                  No extracted pages recorded yet for this document.
                </p>
              ) : (
                pages.map((page) => {
                  const isLowQuality = page.needs_ocr || page.quality_score < 0.7;
                  const isEditingThisPage = editingPageNumber === page.page_number;
                  const isCitedPage = citedPageNumber === page.page_number;

                  return (
                    <div
                      key={page.id}
                      id={`policy-page-${page.page_number}`}
                      className={`rounded-medium border p-4 space-y-3 transition-colors ${
                        isCitedPage
                          ? "border-primary ring-2 ring-ring/30 bg-info/10"
                          : isLowQuality
                            ? "border-warning/30 bg-warning/10"
                            : "border-border bg-background"
                      }`}
                    >
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <div className="flex flex-wrap items-center gap-2">
                          <span className="text-xs font-bold text-foreground">
                            Page {page.page_number}
                          </span>
                          {isCitedPage && (
                            <Badge
                              variant="outline"
                              className="text-[10px] border-primary text-primary bg-card"
                            >
                              Cited Page
                            </Badge>
                          )}
                          <Badge variant="outline" className="text-[10px] font-mono bg-card">
                            {formatLanguageLabel(page.language)}
                          </Badge>
                          <Badge
                            variant={isLowQuality ? "warning" : "success"}
                            className="text-[10px] bg-card"
                          >
                            Quality: {Math.round(page.quality_score * 100)}%
                          </Badge>
                          {isLowQuality ? (
                            <span className="inline-flex items-center gap-1 rounded-full border border-warning/30 bg-warning/15 px-2.5 py-0.5 text-[10px] font-bold text-warning">
                              <AlertTriangle className="h-3 w-3" aria-hidden="true" />
                              Needs OCR / Manual Fix
                            </span>
                          ) : (
                            <span className="inline-flex items-center gap-1 text-[10px] font-semibold text-success">
                              <CheckCircle2 className="h-3 w-3" aria-hidden="true" />
                              {page.ocr_applied ? "OCR Applied" : "Clean Extraction"}
                            </span>
                          )}
                        </div>

                        {canManage && isDraft && !isEditingThisPage && (
                          <Button
                            type="button"
                            variant="outline"
                            size="sm"
                            onClick={() => openPageEditor(page)}
                            aria-label={`Fix Page ${page.page_number} Text`}
                            className="text-xs h-auto py-1 px-2.5 inline-flex items-center gap-1"
                          >
                            <Edit3 className="h-3 w-3" aria-hidden="true" />
                            Fix Page Text
                          </Button>
                        )}
                      </div>

                      {page.error_message && (
                        <p className="text-[11px] font-medium text-destructive bg-destructive/10 border border-destructive/30 rounded-small px-2.5 py-1.5">
                          {formatApiErrorMessage(page.error_message, page.error_message)}
                        </p>
                      )}

                      {isEditingThisPage ? (
                        <form
                          noValidate
                          onSubmit={(e) => void handleSavePageFix(e, page.page_number)}
                          className="space-y-3 bg-card p-3 rounded-small border border-border"
                        >
                          <ErrorSummary
                            items={
                              pageError
                                ? [
                                    {
                                      fieldId: `${pageTextInputId}-${page.page_number}`,
                                      label: `Repaired Text for Page ${page.page_number}`,
                                      message: pageError,
                                    },
                                  ]
                                : []
                            }
                            submitAttempt={pageSubmitAttempt}
                          />
                          <Field
                            controlId={`${pageTextInputId}-${page.page_number}`}
                            className="gap-1"
                          >
                            <FieldLabel required className="text-xs font-semibold text-foreground">
                              Repaired Text for Page {page.page_number}
                            </FieldLabel>
                            <FieldControl>
                              <Textarea
                                name="cleaned_text"
                                dir="auto"
                                rows={6}
                                required
                                value={pageDraftText}
                                onChange={(e) => {
                                  setPageDraftText(e.target.value);
                                  if (pageError) setPageError(null);
                                }}
                                className="bg-card px-3 py-2 text-xs text-foreground"
                              />
                            </FieldControl>
                            <div className="flex items-start justify-between gap-2">
                              <FieldError announce="assertive">{pageError}</FieldError>
                              <CharacterCounter
                                current={countCodePoints(pageDraftText)}
                                max={MAX_POLICY_PAGE_TEXT_CHARS}
                              />
                            </div>
                          </Field>
                          <div className="flex flex-wrap items-center gap-2">
                            <Button
                              type="submit"
                              size="sm"
                              disabled={fixPage.isPending || isOffline}
                              className="bg-primary text-primary-foreground hover:bg-primary-hover text-xs inline-flex items-center gap-1"
                            >
                              <Save className="h-3.5 w-3.5" aria-hidden="true" />
                              {fixPage.isPending
                                ? "Saving & Re-indexing..."
                                : "Save Fix & Re-index"}
                            </Button>
                            <Button
                              type="button"
                              variant="outline"
                              size="sm"
                              onClick={() => setEditingPageNumber(null)}
                              className="text-xs"
                            >
                              Cancel
                            </Button>
                          </div>
                        </form>
                      ) : (
                        <p
                          dir="auto"
                          className="rounded-small bg-card border border-border px-3 py-2.5 text-xs leading-relaxed text-foreground whitespace-pre-wrap"
                        >
                          {page.cleaned_text ||
                            "(Empty page text — click Fix Page Text to supply text)"}
                        </p>
                      )}
                    </div>
                  );
                })
              )}
            </CardContent>
          </Card>

          {/* Parsed Sections & Chunks Panel */}
          <Card className="border border-border bg-card shadow-sm">
            <CardHeader>
              <CardTitle className="text-base text-foreground">
                Parsed Sections &amp; Indexed Chunks ({chunks.length})
              </CardTitle>
              <CardDescription className="text-xs">
                Chunks preserve hierarchical section paths and page provenance. Editing a draft
                chunk updates only its section and embedding vector.
              </CardDescription>
            </CardHeader>
            <CardContent className="space-y-4">
              {chunks.length === 0 ? (
                <p className="text-xs text-muted-foreground">
                  No indexed chunks available yet for this document.
                </p>
              ) : (
                chunks.map((chunk) => {
                  const isEditingThisChunk = editingChunkId === chunk.id;
                  const isCitedChunk = citedChunkId === chunk.id;
                  return (
                    <div
                      key={chunk.id}
                      id={`policy-chunk-${chunk.id}`}
                      className={`rounded-medium border p-4 space-y-2.5 transition-colors ${
                        isCitedChunk
                          ? "border-primary ring-2 ring-ring/30 bg-info/10"
                          : "border-border bg-background"
                      }`}
                    >
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <div className="space-y-1 min-w-0">
                          <div className="flex flex-wrap items-center gap-2">
                            <span className="text-xs font-bold text-foreground">
                              Chunk #{chunk.chunk_index + 1}
                            </span>
                            {isCitedChunk && (
                              <Badge
                                variant="outline"
                                className="text-[10px] border-primary text-primary bg-card"
                              >
                                Cited Source
                              </Badge>
                            )}
                            <Badge variant="outline" className="text-[10px] font-mono">
                              {chunk.page_range}
                            </Badge>
                            <Badge variant="secondary" className="text-[10px]">
                              {chunk.token_count} tokens
                            </Badge>
                            <Badge variant="outline" className="text-[10px] font-mono">
                              {formatLanguageLabel(chunk.language)}
                            </Badge>
                            <VisibilityBadge visibility={chunk.visibility} />
                          </div>
                          <p className="text-[11px] font-semibold text-primary">
                            {chunk.section_path}
                          </p>
                        </div>

                        {canManage && isDraft && !isEditingThisChunk && (
                          <Button
                            type="button"
                            variant="outline"
                            size="sm"
                            onClick={() => openChunkEditor(chunk)}
                            aria-label={`Edit Chunk ${chunk.chunk_index + 1}`}
                            className="text-xs h-auto py-1 px-2.5 inline-flex items-center gap-1"
                          >
                            <Edit3 className="h-3 w-3" aria-hidden="true" />
                            Edit Chunk
                          </Button>
                        )}
                      </div>

                      {chunk.has_injection_flag && (
                        <div className="inline-flex items-center gap-1.5 rounded-small border border-warning/30 bg-warning/10 px-2.5 py-1 text-[11px] font-semibold text-warning">
                          <ShieldAlert className="h-3.5 w-3.5 text-warning" aria-hidden="true" />
                          Prompt-Injection Flagged (Untrusted Text)
                        </div>
                      )}

                      {isEditingThisChunk ? (
                        <form
                          noValidate
                          onSubmit={(e) => void handleSaveChunkEdit(e, chunk.id)}
                          className="space-y-3 bg-card p-3 rounded-small border border-border"
                        >
                          <ErrorSummary
                            items={[
                              ...(chunkSectionError
                                ? [
                                    {
                                      fieldId: `${sectionInputId}-${chunk.id}`,
                                      label: "Section Path",
                                      message: chunkSectionError,
                                    },
                                  ]
                                : []),
                              ...(chunkTextError
                                ? [
                                    {
                                      fieldId: `${chunkTextInputId}-${chunk.id}`,
                                      label: "Chunk Text",
                                      message: chunkTextError,
                                    },
                                  ]
                                : []),
                            ]}
                            submitAttempt={chunkSubmitAttempt}
                          />

                          <Field controlId={`${sectionInputId}-${chunk.id}`} className="gap-1">
                            <FieldLabel className="text-xs font-semibold text-foreground">
                              Section Path
                            </FieldLabel>
                            <FieldControl>
                              <Input
                                name="section_path"
                                type="text"
                                value={chunkDraftSection}
                                onChange={(e) => {
                                  setChunkDraftSection(e.target.value);
                                  if (chunkSectionError) setChunkSectionError(null);
                                }}
                                className="h-8 bg-card px-3 py-1.5 text-xs text-foreground"
                              />
                            </FieldControl>
                            <FieldError announce="assertive">{chunkSectionError}</FieldError>
                          </Field>

                          <Field controlId={`${chunkTextInputId}-${chunk.id}`} className="gap-1">
                            <FieldLabel required className="text-xs font-semibold text-foreground">
                              Chunk Text
                            </FieldLabel>
                            <FieldControl>
                              <Textarea
                                name="text"
                                dir="auto"
                                rows={5}
                                required
                                value={chunkDraftText}
                                onChange={(e) => {
                                  setChunkDraftText(e.target.value);
                                  if (chunkTextError) setChunkTextError(null);
                                }}
                                className="bg-card px-3 py-2 text-xs text-foreground"
                              />
                            </FieldControl>
                            <div className="flex items-start justify-between gap-2">
                              <FieldError announce="assertive">{chunkTextError}</FieldError>
                              <CharacterCounter
                                current={countCodePoints(chunkDraftText)}
                                max={MAX_POLICY_CHUNK_TEXT_CHARS}
                              />
                            </div>
                          </Field>

                          <div className="inline-flex items-center gap-2">
                            <Checkbox
                              id={`${markReviewedId}-${chunk.id}`}
                              checked={chunkMarkReviewed}
                              onCheckedChange={(checked) => setChunkMarkReviewed(checked === true)}
                            />
                            <Label
                              htmlFor={`${markReviewedId}-${chunk.id}`}
                              className="cursor-pointer text-xs text-foreground"
                            >
                              Clear prompt-injection warning and mark chunk reviewed
                            </Label>
                          </div>

                          <div className="flex flex-wrap items-center gap-2">
                            <Button
                              type="submit"
                              size="sm"
                              disabled={fixChunk.isPending || isOffline}
                              className="bg-primary text-primary-foreground hover:bg-primary-hover text-xs inline-flex items-center gap-1"
                            >
                              <Save className="h-3.5 w-3.5" aria-hidden="true" />
                              {fixChunk.isPending ? "Saving Chunk..." : "Save Chunk"}
                            </Button>
                            <Button
                              type="button"
                              variant="outline"
                              size="sm"
                              onClick={() => setEditingChunkId(null)}
                              className="text-xs"
                            >
                              Cancel
                            </Button>
                          </div>
                        </form>
                      ) : (
                        <p
                          dir="auto"
                          className="rounded-small bg-card border border-border px-3 py-2.5 text-xs leading-relaxed text-foreground whitespace-pre-wrap"
                        >
                          <LangText>{chunk.text}</LangText>
                        </p>
                      )}
                    </div>
                  );
                })
              )}
            </CardContent>
          </Card>
        </>
      )}
    </div>
  );
}

export default function PolicyPreviewPage() {
  return (
    <Suspense
      fallback={
        <div className="space-y-6 bg-background pb-10">
          <Card className="border border-border bg-card">
            <CardContent className="py-12 text-center text-xs text-muted-foreground">
              Loading extracted policy pages and chunks...
            </CardContent>
          </Card>
        </div>
      }
    >
      <PolicyPreviewContent />
    </Suspense>
  );
}
