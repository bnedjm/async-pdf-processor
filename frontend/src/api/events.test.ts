import { SseParser, subscribeBatch, type BatchListener, type LiveMode } from "./events";
import type { BatchDetail, DocumentEvent } from "./types";

describe("SseParser", () => {
  it("parses events split across chunks, with CRLF and comments", () => {
    const parser = new SseParser();
    expect(parser.feed("retry: 3000\r\n\r\nid: 1-0\r\nevent: snap")).toEqual([]);
    const messages = parser.feed('shot\r\ndata: {"a":1}\r\n\r\n: ping\n\nid: 2-0\nevent: document\ndata: {"b":\ndata: 2}\n\n');
    expect(messages).toEqual([
      { event: "snapshot", data: '{"a":1}', id: "1-0" },
      { event: "document", data: '{"b":\n2}', id: "2-0" },
    ]);
    expect(parser.retryMs).toBe(3000);
  });

  it("keeps a trailing CR for the next chunk", () => {
    const parser = new SseParser();
    expect(parser.feed("data: x\r")).toEqual([]);
    expect(parser.feed("\n\r\n")).toEqual([{ event: "message", data: "x", id: null }]);
  });

  it("ignores comments, unknown fields and empty events", () => {
    const parser = new SseParser();
    expect(parser.feed(": ping\n\nfoo: bar\n\nevent: x\n\n")).toEqual([]);
  });
});

// --- subscribeBatch against a fake server -----------------------------------------------

const encoder = new TextEncoder();

function streamResponse(chunks: string[], { hold = false } = {}): Response {
  const body = new ReadableStream<Uint8Array>({
    start(controller) {
      for (const chunk of chunks) controller.enqueue(encoder.encode(chunk));
      if (!hold) controller.close();
    },
  });
  return new Response(body, { status: 200, headers: { "content-type": "text/event-stream" } });
}

function sse(event: string, data: unknown, id?: string): string {
  return `${id ? `id: ${id}\n` : ""}event: ${event}\ndata: ${JSON.stringify(data)}\n\n`;
}

function batch(statuses: BatchDetail["documents"][number]["status"][]): BatchDetail {
  return {
    batch_id: "b1",
    parser: "pypdf",
    status: "processing",
    counts: {},
    created_at: "2026-12-08T00:00:00Z",
    document_count: statuses.length,
    last_event_id: "1-0",
    documents: statuses.map((status, i) => ({
      id: `d${String(i)}`,
      batch_id: "b1",
      filename: `f${String(i)}.pdf`,
      parser: "pypdf",
      status,
      content_format: "text",
      size_bytes: 1,
      page_count: null,
      summary: null,
      summary_error: null,
      error: null,
      warnings: [],
      processing: { deliveries: 0 },
      updated_at: "2026-12-08T00:00:00Z",
      expires_at: "2026-12-09T00:00:00Z",
    })),
  };
}

interface Recorder extends BatchListener {
  log: string[];
  modes: LiveMode[];
  done: Promise<void>;
}

function recorder(): Recorder {
  let finish!: () => void;
  const done = new Promise<void>((resolve) => {
    finish = resolve;
  });
  const log: string[] = [];
  const modes: LiveMode[] = [];
  return {
    log,
    modes,
    done,
    snapshot: (b: BatchDetail) => log.push(`snapshot:${b.documents.map((d) => d.status).join(",")}`),
    document: (e: DocumentEvent) => log.push(`document:${e.id}:${e.status}`),
    complete: () => {
      log.push("complete");
      finish();
    },
    deleted: () => {
      log.push("deleted");
      finish();
    },
    mode: (m: LiveMode) => modes.push(m),
    error: (e) => {
      log.push(`error:${String(e.status)}`);
      finish();
    },
  };
}

const noSleep = async (): Promise<void> => {
  await Promise.resolve();
};

describe("subscribeBatch", () => {
  it("delivers snapshot, document events and complete, then stops", async () => {
    const fetchImpl = vi.fn(() =>
      Promise.resolve(
        streamResponse([
          "retry: 3000\n\n",
          sse("snapshot", batch(["queued"]), "1-0"),
          ": ping\n\n",
          sse("document", { id: "d0", status: "parsing" }, "2-0"),
          sse("complete", batch(["completed"])),
        ]),
      ),
    );
    const rec = recorder();
    subscribeBatch("k", "b1", rec, { fetchImpl, sleep: noSleep });
    await rec.done;
    expect(rec.log).toEqual(["snapshot:queued", "document:d0:parsing", "complete"]);
    expect(fetchImpl).toHaveBeenCalledTimes(1);
    const [, init] = fetchImpl.mock.calls[0] as unknown as [string, RequestInit];
    expect((init.headers as Record<string, string>).Authorization).toBe("Bearer k");
  });

  it("resumes with Last-Event-ID after the connection drops", async () => {
    const responses = [
      streamResponse([sse("snapshot", batch(["queued"]), "1-0"), sse("document", { id: "d0", status: "parsing" }, "2-0")]),
      streamResponse([sse("document", { id: "d0", status: "summarizing" }, "3-0"), sse("complete", batch(["completed"]))]),
    ];
    const fetchImpl = vi.fn(() => Promise.resolve(responses.shift() ?? new Response(null, { status: 500 })));
    const rec = recorder();
    subscribeBatch("k", "b1", rec, { fetchImpl, sleep: noSleep });
    await rec.done;
    expect(rec.log).toEqual(["snapshot:queued", "document:d0:parsing", "document:d0:summarizing", "complete"]);
    const second = fetchImpl.mock.calls[1] as unknown as [string, RequestInit];
    expect((second[1].headers as Record<string, string>)["Last-Event-ID"]).toBe("2-0");
    expect(rec.modes).toContain("reconnecting");
  });

  it("falls back to ETag polling when the server is at capacity", async () => {
    const etag = 'W/"abc"';
    const calls: { url: string; headers: Record<string, string> }[] = [];
    let polls = 0;
    const fetchImpl = vi.fn((url: string, init: RequestInit) => {
      const headers = init.headers as Record<string, string>;
      calls.push({ url, headers });
      if (url.endsWith("/events")) {
        return Promise.resolve(
          new Response(JSON.stringify({ code: "sse_capacity", detail: "busy" }), {
            status: 503,
            headers: { "retry-after": "5", "content-type": "application/problem+json" },
          }),
        );
      }
      polls += 1;
      if (polls === 1) return Promise.resolve(Response.json(batch(["parsing"]), { headers: { etag } }));
      if (polls === 2) return Promise.resolve(new Response(null, { status: 304 }));
      return Promise.resolve(Response.json(batch(["completed"]), { headers: { etag: 'W/"def"' } }));
    });
    const rec = recorder();
    subscribeBatch("k", "b1", rec, { fetchImpl: fetchImpl as unknown as typeof fetch, sleep: noSleep });
    await rec.done;
    expect(rec.modes).toContain("polling");
    expect(rec.log).toEqual(["snapshot:parsing", "complete"]);
    const polled = calls.filter((c) => !c.url.endsWith("/events"));
    expect(polled[0]?.headers["If-None-Match"]).toBeUndefined();
    expect(polled[1]?.headers["If-None-Match"]).toBe(etag);
  });

  it("switches to polling after repeated stream failures", async () => {
    let streamCalls = 0;
    const fetchImpl = vi.fn((url: string) => {
      if (url.endsWith("/events")) {
        streamCalls += 1;
        return Promise.reject(new TypeError("network down"));
      }
      return Promise.resolve(Response.json(batch(["completed"])));
    });
    const rec = recorder();
    subscribeBatch("k", "b1", rec, {
      fetchImpl: fetchImpl as unknown as typeof fetch,
      sleep: noSleep,
      maxStreamFailures: 3,
    });
    await rec.done;
    expect(streamCalls).toBe(3);
    expect(rec.log).toEqual(["complete"]);
  });

  it("reports a deleted batch and an invalid key", async () => {
    const gone = recorder();
    subscribeBatch("k", "b1", gone, {
      fetchImpl: () => Promise.resolve(streamResponse([sse("snapshot", batch(["queued"]), "1-0"), sse("deleted", { batch_id: "b1" })])),
      sleep: noSleep,
    });
    await gone.done;
    expect(gone.log).toEqual(["snapshot:queued", "deleted"]);

    const unauthorised = recorder();
    subscribeBatch("bad", "b1", unauthorised, {
      fetchImpl: () =>
        Promise.resolve(Response.json({ code: "unauthenticated", detail: "no" }, { status: 401 })),
      sleep: noSleep,
    });
    await unauthorised.done;
    expect(unauthorised.log).toEqual(["error:401"]);
  });

  it("stops reading when unsubscribed", async () => {
    let aborted = false;
    const fetchImpl = (_url: string, init: RequestInit): Promise<Response> => {
      init.signal?.addEventListener("abort", () => {
        aborted = true;
      });
      return Promise.resolve(streamResponse([sse("snapshot", batch(["queued"]), "1-0")], { hold: true }));
    };
    const rec = recorder();
    const stop = subscribeBatch("k", "b1", rec, { fetchImpl: fetchImpl as typeof fetch, sleep: noSleep });
    await vi.waitFor(() => {
      expect(rec.log).toEqual(["snapshot:queued"]);
    });
    stop();
    expect(aborted).toBe(true);
  });
});
