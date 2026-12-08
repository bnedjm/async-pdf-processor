import type {
  BatchDetail,
  BatchList,
  DocumentInfo,
  PagesResponse,
  ParserId,
  ParsersResponse,
  UploadResponse,
} from "./types";

export const API_BASE = "/api/v1";

/** An RFC 9457 problem from the API, or a network failure (status 0). */
export class ApiError extends Error {
  constructor(
    readonly status: number,
    readonly code: string,
    message: string,
    readonly retryAfterSeconds: number | null = null,
    readonly requestId: string | null = null,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

interface Problem {
  code?: string;
  title?: string;
  detail?: string;
  request_id?: string;
}

export async function toApiError(response: Response): Promise<ApiError> {
  let problem: Problem = {};
  try {
    problem = (await response.json()) as Problem;
  } catch {
    // Not JSON (e.g. an edge error page): fall back to the status line.
  }
  const retry = Number(response.headers.get("retry-after"));
  return new ApiError(
    response.status,
    problem.code ?? `http_${String(response.status)}`,
    problem.detail ?? problem.title ?? response.statusText,
    Number.isFinite(retry) && retry > 0 ? retry : null,
    problem.request_id ?? response.headers.get("x-request-id"),
  );
}

export class ApiClient {
  constructor(
    private readonly apiKey: string,
    private readonly fetchImpl: typeof fetch = (...args) => fetch(...args),
  ) {}

  headers(extra: Record<string, string> = {}): Record<string, string> {
    return { Authorization: `Bearer ${this.apiKey}`, ...extra };
  }

  async request(path: string, init: RequestInit = {}): Promise<Response> {
    let response: Response;
    try {
      response = await this.fetchImpl(API_BASE + path, {
        ...init,
        headers: { ...this.headers(), ...(init.headers as Record<string, string> | undefined) },
      });
    } catch (error) {
      if (error instanceof DOMException && error.name === "AbortError") throw error;
      throw new ApiError(0, "network_error", "The server could not be reached. Check your connection and try again.");
    }
    if (!response.ok && response.status !== 304) throw await toApiError(response);
    return response;
  }

  async json<T>(path: string, init?: RequestInit): Promise<T> {
    const response = await this.request(path, init);
    return (await response.json()) as T;
  }

  parsers(): Promise<ParsersResponse> {
    return this.json("/parsers");
  }

  batches(cursor?: string): Promise<BatchList> {
    const query = cursor ? `?limit=20&cursor=${encodeURIComponent(cursor)}` : "?limit=20";
    return this.json(`/batches${query}`);
  }

  batch(batchId: string): Promise<BatchDetail> {
    return this.json(`/batches/${encodeURIComponent(batchId)}`);
  }

  /** For polling: null when unchanged since `etag` (304). */
  async batchIfChanged(
    batchId: string,
    etag: string | null,
    signal?: AbortSignal,
  ): Promise<{ batch: BatchDetail; etag: string | null } | null> {
    const init: RequestInit = etag ? { headers: { "If-None-Match": etag } } : {};
    if (signal) init.signal = signal;
    const response = await this.request(`/batches/${encodeURIComponent(batchId)}`, init);
    if (response.status === 304) return null;
    return { batch: (await response.json()) as BatchDetail, etag: response.headers.get("etag") };
  }

  document(documentId: string): Promise<DocumentInfo> {
    return this.json(`/documents/${encodeURIComponent(documentId)}`);
  }

  pages(documentId: string, offset: number, limit: number): Promise<PagesResponse> {
    return this.json(
      `/documents/${encodeURIComponent(documentId)}/pages?offset=${String(offset)}&limit=${String(limit)}`,
    );
  }

  upload(files: File[], parser: ParserId): Promise<UploadResponse> {
    const form = new FormData();
    form.append("parser", parser);
    for (const file of files) form.append("files", file, file.name);
    // The same key on a retry returns the original batch instead of a duplicate.
    return this.json("/documents", {
      method: "POST",
      body: form,
      headers: { "Idempotency-Key": crypto.randomUUID() },
    });
  }

  async deleteBatch(batchId: string): Promise<void> {
    await this.request(`/batches/${encodeURIComponent(batchId)}`, { method: "DELETE" });
  }
}
