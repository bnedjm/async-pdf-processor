import type { BatchStatus, DocumentStatus } from "../api/types";

export const STATUS_LABEL: Record<DocumentStatus, string> = {
  queued: "Waiting",
  parsing: "Reading pages",
  summarizing: "Summarizing",
  completed: "Done",
  failed: "Failed",
  cancelled: "Cancelled",
};

export const BATCH_LABEL: Record<BatchStatus, string> = {
  queued: "Waiting",
  processing: "In progress",
  completed: "Done",
  partially_failed: "Done, with failures",
  failed: "Failed",
  cancelled: "Cancelled",
};

/** What a stored error code means for the person reading it (docs/05 §10). */
const ERROR_TEXT: Record<string, string> = {
  invalid_pdf: "The file isn't a readable PDF.",
  encrypted_pdf: "The PDF is password-protected. Remove the password and upload it again.",
  too_many_pages: "The PDF has more pages than this service accepts.",
  page_too_large: "A page is too large to send to Gemini. Try the PyPDF parser.",
  unprocessable_pdf: "The PDF could not be processed safely and was stopped.",
  result_too_large: "The extracted content is larger than this service keeps.",
  object_not_found: "The uploaded file was no longer available.",
  max_deliveries_exceeded: "Processing kept failing. An operator can retry it.",
  llm_blocked: "Gemini refused to process this content.",
  llm_bad_request: "Gemini rejected the request for this file.",
  llm_unavailable: "Gemini was unavailable; an operator can retry later.",
};

const SUMMARY_ERROR_TEXT: Record<string, string> = {
  summarizer_unavailable: "No summary: no Gemini key is configured on the server.",
  no_extractable_text: "No summary: the pages contain no text.",
  llm_blocked: "No summary: Gemini refused to summarize this content.",
  llm_bad_request: "No summary: Gemini rejected the request.",
  llm_unavailable: "No summary: Gemini was unavailable. An operator can retry it.",
};

export function errorText(code: string, message?: string | null): string {
  return ERROR_TEXT[code] ?? message ?? `Processing failed (${code}).`;
}

export function summaryErrorText(code: string): string {
  return SUMMARY_ERROR_TEXT[code] ?? `No summary (${code}).`;
}

const relative = new Intl.RelativeTimeFormat(undefined, { numeric: "auto" });

export function timeAgo(iso: string, now: number = Date.now()): string {
  const seconds = Math.round((new Date(iso).getTime() - now) / 1000);
  const abs = Math.abs(seconds);
  if (abs < 60) return relative.format(seconds, "second");
  if (abs < 3600) return relative.format(Math.round(seconds / 60), "minute");
  if (abs < 86400) return relative.format(Math.round(seconds / 3600), "hour");
  return relative.format(Math.round(seconds / 86400), "day");
}

/** [2, 5, 6, 7, 9] → "2, 5–7, 9" */
export function pageRanges(pages: number[]): string {
  const sorted = [...new Set(pages)].sort((a, b) => a - b);
  const parts: string[] = [];
  let start: number | undefined;
  let previous: number | undefined;
  const close = (): void => {
    if (start === undefined || previous === undefined) return;
    parts.push(start === previous ? String(start) : `${String(start)}\u2013${String(previous)}`);
  };
  for (const page of sorted) {
    if (previous !== undefined && page === previous + 1) {
      previous = page;
      continue;
    }
    close();
    start = page;
    previous = page;
  }
  close();
  return parts.join(", ");
}

/** Warnings like "pages_without_text:[2,5,6,7]" → readable sentences. */
export function warningText(warning: string): string {
  const match = /^([a-z_]+):\[([\d,]*)\]$/.exec(warning);
  if (!match) return warning;
  const [, kind = "", list = ""] = match;
  const pages = list.split(",").filter(Boolean).map(Number);
  const where = `${pages.length === 1 ? "Page" : "Pages"} ${pageRanges(pages)}`;
  switch (kind) {
    case "pages_without_text":
      return `${where}: no text found.`;
    case "page_blocked":
      return `${where}: Gemini refused the content, left empty.`;
    case "page_recitation":
      return `${where}: Gemini withheld the content (recitation), left empty.`;
    case "page_truncated":
      return `${where}: cut short at the output limit.`;
    case "page_failed":
      return `${where}: could not be converted, left empty.`;
    default:
      return warning;
  }
}
