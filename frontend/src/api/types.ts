// Response shapes of the API (docs/03-api-spec.md). Kept by hand: the API is small and
// these types document exactly what the UI relies on.

export type ParserId = "pypdf" | "gemini";
export type ContentFormat = "text" | "markdown";
export type DocumentStatus =
  | "queued"
  | "parsing"
  | "summarizing"
  | "completed"
  | "failed"
  | "cancelled";
export type BatchStatus =
  | "queued"
  | "processing"
  | "completed"
  | "partially_failed"
  | "failed"
  | "cancelled";

export const TERMINAL: ReadonlySet<DocumentStatus> = new Set(["completed", "failed", "cancelled"]);

export interface ParserInfo {
  id: ParserId;
  label: string;
  output: ContentFormat;
  available: boolean;
  reason?: string | null;
}

export interface UploadLimits {
  max_file_bytes: number;
  max_files: number;
  max_request_bytes: number;
  max_pages: number;
}

export interface ParsersResponse {
  parsers: ParserInfo[];
  llm: {
    backend: string;
    model: string;
    available: boolean;
    /** closed | open | half_open */
    circuit: string;
    data_notice: string;
  };
  limits: UploadLimits;
}

export interface DocumentInfo {
  id: string;
  batch_id: string;
  filename: string;
  parser: ParserId;
  status: DocumentStatus;
  content_format: ContentFormat;
  size_bytes: number;
  page_count: number | null;
  summary: string | null;
  summary_error: string | null;
  error: { code: string; message?: string | null } | null;
  warnings: string[];
  processing: {
    model?: string | null;
    prompt_version?: string | null;
    parser_version?: string | null;
    deliveries: number;
  };
  updated_at: string;
  expires_at: string;
}

export interface BatchSummary {
  batch_id: string;
  parser: ParserId;
  status: BatchStatus;
  counts: Partial<Record<DocumentStatus, number>>;
  created_at: string;
  document_count: number;
}

export interface BatchDetail extends BatchSummary {
  last_event_id: string | null;
  documents: DocumentInfo[];
}

export interface BatchList {
  items: BatchSummary[];
  next_cursor: string | null;
}

export interface PagesResponse {
  document_id: string;
  status: DocumentStatus;
  content_format: ContentFormat;
  page_count: number | null;
  offset: number;
  limit: number;
  pages: { page_number: number; content: string }[];
}

export interface UploadResponse {
  batch_id: string;
  parser: ParserId;
  documents: { id: string; filename: string; status: DocumentStatus }[];
}

/** A `document` SSE event: the changed fields of one document. */
export interface DocumentEvent {
  id: string;
  status: DocumentStatus;
  updated_at?: string;
  page_count?: number;
  error_code?: string;
  summary_error?: string;
}
