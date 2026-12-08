import { useEffect, useId, useMemo, useState } from "react";

import { ApiError, type ApiClient } from "../api/client";
import type { DocumentInfo } from "../api/types";
import { errorText, summaryErrorText, warningText } from "../lib/format";
import { formatBytes } from "../lib/validate";
import { PageStrip } from "./PageStrip";
import { PlainText, SafeMarkdown } from "./SafeMarkdown";
import { StatusBadge } from "./StatusBadge";

const WINDOW = 10;

/** Pages that carry a warning, from strings like "page_blocked:[3,4]". */
export function flaggedPages(warnings: string[]): Set<number> {
  const pages = new Set<number>();
  for (const warning of warnings) {
    const list = /\[([\d,]*)\]$/.exec(warning)?.[1] ?? "";
    for (const n of list.split(",")) if (n) pages.add(Number(n));
  }
  return pages;
}

interface Props {
  api: ApiClient;
  document: DocumentInfo;
}

export function DocumentReader({ api, document: doc }: Props) {
  const [page, setPage] = useState(1);
  const [cache, setCache] = useState<Map<number, string>>(() => new Map());
  const [loadError, setLoadError] = useState<string | null>(null);
  const headingId = useId();
  const pageCount = doc.page_count ?? 0;
  const parsed = pageCount > 0 && (doc.status === "summarizing" || doc.status === "completed");
  const flagged = useMemo(() => flaggedPages(doc.warnings), [doc.warnings]);

  const windowStart = Math.floor((page - 1) / WINDOW) * WINDOW;
  const content = cache.get(page);
  useEffect(() => {
    if (!parsed || content !== undefined) return undefined;
    let cancelled = false;
    api
      .pages(doc.id, windowStart, WINDOW)
      .then((result) => {
        if (cancelled) return;
        setCache((current) => {
          const next = new Map(current);
          for (const p of result.pages) next.set(p.page_number, p.content);
          return next;
        });
      })
      .catch((caught: unknown) => {
        if (!cancelled) {
          setLoadError(caught instanceof ApiError ? caught.message : "The page could not be loaded.");
        }
      });
    return () => {
      cancelled = true;
    };
  }, [api, doc.id, parsed, windowStart, content]);

  return (
    <article className="reader" aria-labelledby={headingId}>
      <header className="reader-head">
        <h3 id={headingId}>{doc.filename}</h3>
        <p className="reader-meta">
          <StatusBadge status={doc.status} />
          <span>{doc.content_format === "markdown" ? "Markdown" : "Plain text"}</span>
          {pageCount > 0 && <span>{pageCount === 1 ? "1 page" : `${String(pageCount)} pages`}</span>}
          <span>{formatBytes(doc.size_bytes)}</span>
        </p>
      </header>

      {doc.error && (
        <p className="error reader-error" role="alert">
          {errorText(doc.error.code, doc.error.message)}
        </p>
      )}

      <section className="summary" aria-label="Summary">
        <h4>Summary</h4>
        {doc.summary ? (
          <SafeMarkdown>{doc.summary}</SafeMarkdown>
        ) : doc.summary_error ? (
          <p className="muted">{summaryErrorText(doc.summary_error)}</p>
        ) : doc.status === "failed" || doc.status === "cancelled" ? (
          <p className="muted">No summary.</p>
        ) : (
          <p className="muted">The summary is written after the pages are read.</p>
        )}
      </section>

      {doc.warnings.length > 0 && (
        <ul className="warnings" aria-label="Warnings">
          {doc.warnings.map((w) => (
            <li key={w}>{warningText(w)}</li>
          ))}
        </ul>
      )}

      {parsed ? (
        <section className="pages" aria-label="Pages">
          <PageStrip pageCount={pageCount} current={page} onSelect={setPage} flagged={flagged} />
          <div className="sheet" aria-live="polite" aria-busy={content === undefined}>
            <p className="sheet-number">Page {page}</p>
            {loadError ? (
              <p className="error">{loadError}</p>
            ) : content === undefined ? (
              <p className="muted">Loading page {page}…</p>
            ) : content.trim() === "" ? (
              <p className="muted">This page has no text.</p>
            ) : doc.content_format === "markdown" ? (
              <SafeMarkdown>{content}</SafeMarkdown>
            ) : (
              <PlainText>{content}</PlainText>
            )}
          </div>
          <div className="pager">
            <button
              type="button"
              disabled={page <= 1}
              onClick={() => {
                setPage(page - 1);
              }}
            >
              Previous page
            </button>
            <button
              type="button"
              disabled={page >= pageCount}
              onClick={() => {
                setPage(page + 1);
              }}
            >
              Next page
            </button>
          </div>
        </section>
      ) : (
        doc.status !== "failed" &&
        doc.status !== "cancelled" && (
          <p className="muted">Pages appear here as soon as they are read.</p>
        )
      )}
    </article>
  );
}
