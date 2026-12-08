// Live batch updates (docs/03 "Server-Sent Events", ADR-0008).
//
// EventSource can't send an Authorization header, so the stream is read with fetch and
// parsed here (WHATWG "event stream interpretation"). On a dropped connection it
// reconnects with Last-Event-ID, so no change is missed. If streaming isn't possible
// (503 sse_capacity, or repeated failures) it polls GET /batches/{id} with ETags instead.

import { API_BASE, ApiError, toApiError } from "./client";
import { TERMINAL, type BatchDetail, type DocumentEvent } from "./types";

export interface SseMessage {
  event: string;
  data: string;
  id: string | null;
}

/** Incremental parser: feed decoded text chunks, get complete messages back. */
export class SseParser {
  private buffer = "";
  private dataLines: string[] = [];
  private eventType = "";
  private lastId: string | null = null;
  retryMs: number | null = null;

  feed(chunk: string): SseMessage[] {
    this.buffer += chunk;
    const messages: SseMessage[] = [];
    // A trailing "\r" may be the first half of "\r\n": keep it for the next chunk.
    const lines = this.buffer.split(/\r\n|\n|\r(?!$)/);
    this.buffer = lines.pop() ?? "";
    for (const line of lines) {
      if (line === "") {
        if (this.dataLines.length > 0) {
          messages.push({
            event: this.eventType || "message",
            data: this.dataLines.join("\n"),
            id: this.lastId,
          });
        }
        this.dataLines = [];
        this.eventType = "";
        continue;
      }
      if (line.startsWith(":")) continue; // comment (": ping")
      const colon = line.indexOf(":");
      const field = colon === -1 ? line : line.slice(0, colon);
      let value = colon === -1 ? "" : line.slice(colon + 1);
      if (value.startsWith(" ")) value = value.slice(1);
      if (field === "data") this.dataLines.push(value);
      else if (field === "event") this.eventType = value;
      else if (field === "id" && !value.includes("\0")) this.lastId = value;
      else if (field === "retry" && /^\d+$/.test(value)) this.retryMs = Number(value);
    }
    return messages;
  }
}

export type LiveMode = "connecting" | "live" | "reconnecting" | "polling" | "done";

export interface BatchListener {
  /** Full state: initial snapshot, a snapshot after a gap, or a changed poll result. */
  snapshot(batch: BatchDetail): void;
  /** One document changed. */
  document(event: DocumentEvent): void;
  /** Every document is finished; `batch` is the final state. */
  complete(batch: BatchDetail): void;
  /** The batch no longer exists (deleted or expired). */
  deleted(): void;
  mode(mode: LiveMode): void;
  error(error: ApiError): void;
}

export interface SubscribeOptions {
  fetchImpl?: typeof fetch;
  sleep?: (ms: number, signal: AbortSignal) => Promise<void>;
  pollIntervalMs?: number;
  /** Consecutive failed connections before switching to polling. */
  maxStreamFailures?: number;
}

const defaultSleep = (ms: number, signal: AbortSignal): Promise<void> =>
  new Promise((resolve) => {
    const timer = setTimeout(resolve, ms);
    signal.addEventListener(
      "abort",
      () => {
        clearTimeout(timer);
        resolve();
      },
      { once: true },
    );
  });

/** Follow one batch until it finishes or `stop()` is called. */
export function subscribeBatch(
  apiKey: string,
  batchId: string,
  listener: BatchListener,
  options: SubscribeOptions = {},
): () => void {
  const fetchImpl = options.fetchImpl ?? ((...args) => fetch(...args));
  const sleep = options.sleep ?? defaultSleep;
  const pollIntervalMs = options.pollIntervalMs ?? 3000;
  const maxFailures = options.maxStreamFailures ?? 3;
  const controller = new AbortController();
  const { signal } = controller;
  // Read through a function: TypeScript narrows `signal.aborted` and can't see it change
  // across awaits.
  const stopped = (): boolean => signal.aborted;
  const url = `${API_BASE}/batches/${encodeURIComponent(batchId)}/events`;

  let lastEventId: string | null = null;
  let retryMs = 3000;

  /** Returns "done" when finished, "retry" to reconnect, "poll" to switch to polling. */
  async function stream(): Promise<"done" | "retry" | "poll"> {
    const headers: Record<string, string> = {
      Authorization: `Bearer ${apiKey}`,
      Accept: "text/event-stream",
    };
    if (lastEventId) headers["Last-Event-ID"] = lastEventId;
    const response = await fetchImpl(url, { headers, signal, cache: "no-store" });
    if (response.status === 404) {
      listener.deleted();
      return "done";
    }
    if (response.status === 503) {
      const error = await toApiError(response);
      if (error.code === "sse_capacity") return "poll";
      throw error;
    }
    if (!response.ok) throw await toApiError(response);
    if (!response.body) return "poll";

    listener.mode("live");
    const parser = new SseParser();
    const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
    try {
      for (;;) {
        const { value, done } = await reader.read();
        if (done) return "retry"; // closed without `complete`: reconnect and resume
        for (const message of parser.feed(value)) {
          if (message.id) lastEventId = message.id;
          if (parser.retryMs) retryMs = parser.retryMs;
          const data: unknown = JSON.parse(message.data);
          switch (message.event) {
            case "snapshot":
              listener.snapshot(data as BatchDetail);
              break;
            case "document":
              listener.document(data as DocumentEvent);
              break;
            case "complete":
              listener.complete(data as BatchDetail);
              return "done";
            case "deleted":
              listener.deleted();
              return "done";
            default:
              break; // unknown events are ignored (forward compatible)
          }
        }
      }
    } finally {
      reader.releaseLock();
    }
  }

  async function poll(): Promise<void> {
    listener.mode("polling");
    let etag: string | null = null;
    const client = { batchIfChanged: makePoller(apiKey, fetchImpl) };
    while (!stopped()) {
      let wait = pollIntervalMs;
      try {
        const result = await client.batchIfChanged(batchId, etag, signal);
        if (result) {
          etag = result.etag;
          if (result.batch.documents.every((d) => TERMINAL.has(d.status))) {
            listener.complete(result.batch);
            return;
          }
          listener.snapshot(result.batch);
        }
      } catch (error) {
        if (stopped()) return;
        if (error instanceof ApiError && error.status === 404) {
          listener.deleted();
          return;
        }
        if (error instanceof ApiError) {
          if (error.status === 401 || error.status === 403) {
            listener.error(error);
            return;
          }
          if (error.retryAfterSeconds) wait = error.retryAfterSeconds * 1000;
        }
      }
      await sleep(wait, signal);
    }
  }

  async function run(): Promise<void> {
    listener.mode("connecting");
    let failures = 0;
    while (!stopped()) {
      let outcome: "done" | "retry" | "poll";
      try {
        outcome = await stream();
        failures = 0;
      } catch (error) {
        if (stopped()) return;
        if (error instanceof ApiError && (error.status === 401 || error.status === 403)) {
          listener.error(error);
          return;
        }
        failures += 1;
        outcome = failures >= maxFailures ? "poll" : "retry";
      }
      if (outcome === "done") {
        listener.mode("done");
        return;
      }
      if (outcome === "poll") {
        await poll();
        if (!stopped()) listener.mode("done");
        return;
      }
      listener.mode("reconnecting");
      // Back off on repeated failures (server's `retry` first, then doubling, max 30 s).
      await sleep(Math.min(30_000, retryMs * 2 ** Math.max(0, failures - 1)), signal);
    }
  }

  void run();
  return () => {
    controller.abort();
  };
}

function makePoller(apiKey: string, fetchImpl: typeof fetch) {
  return async (
    batchId: string,
    etag: string | null,
    signal: AbortSignal,
  ): Promise<{ batch: BatchDetail; etag: string | null } | null> => {
    const headers: Record<string, string> = { Authorization: `Bearer ${apiKey}` };
    if (etag) headers["If-None-Match"] = etag;
    let response: Response;
    try {
      response = await fetchImpl(`${API_BASE}/batches/${encodeURIComponent(batchId)}`, {
        headers,
        signal,
        cache: "no-store",
      });
    } catch (error) {
      if (signal.aborted) throw error;
      throw new ApiError(0, "network_error", "The server could not be reached.");
    }
    if (response.status === 304) return null;
    if (!response.ok) throw await toApiError(response);
    return { batch: (await response.json()) as BatchDetail, etag: response.headers.get("etag") };
  };
}
