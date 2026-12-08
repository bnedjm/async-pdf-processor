import { act, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { ApiClient } from "../api/client";
import type { BatchDetail, DocumentInfo, ParsersResponse } from "../api/types";
import { BatchView } from "./BatchView";
import { KEY_STORAGE, KeyGate } from "./KeyGate";
import { PageStrip } from "./PageStrip";
import { Uploader } from "./Uploader";

const parsers: ParsersResponse = {
  parsers: [
    { id: "pypdf", label: "PyPDF (text)", output: "text", available: true },
    { id: "gemini", label: "Gemini gemini-3.5-flash-lite (markdown)", output: "markdown", available: false, reason: "no LLM backend configured" },
  ],
  llm: { backend: "ai_studio", model: "m", available: true, circuit: "closed", data_notice: "Summaries are sent to Google." },
  limits: { max_file_bytes: 1000, max_files: 3, max_request_bytes: 3000, max_pages: 300 },
};

function doc(overrides: Partial<DocumentInfo> = {}): DocumentInfo {
  return {
    id: "d1",
    batch_id: "01a253bf-7288-7d32-b132-3faa60deffcc",
    filename: "report.pdf",
    parser: "pypdf",
    status: "queued",
    content_format: "text",
    size_bytes: 2048,
    page_count: null,
    summary: null,
    summary_error: null,
    error: null,
    warnings: [],
    processing: { deliveries: 0 },
    updated_at: "2026-12-08T10:00:00.000Z",
    expires_at: "2026-12-09T10:00:00.000Z",
    ...overrides,
  };
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("KeyGate", () => {
  it("checks the key, keeps it for the session and hands it over", async () => {
    const fetchMock = vi.fn(() => Promise.resolve(Response.json(parsers)));
    vi.stubGlobal("fetch", fetchMock);
    const accepted = vi.fn();
    render(<KeyGate onAccepted={accepted} />);
    await userEvent.type(screen.getByLabelText("API key"), "app_secret");
    await userEvent.click(screen.getByRole("button", { name: "Continue" }));
    expect(accepted).toHaveBeenCalledWith("app_secret", parsers);
    expect(window.sessionStorage.getItem(KEY_STORAGE)).toBe("app_secret");
    expect(window.localStorage.length).toBe(0); // never persisted beyond the tab
  });

  it("explains an invalid key and stores nothing", async () => {
    vi.stubGlobal("fetch", () =>
      Promise.resolve(Response.json({ code: "unauthenticated", detail: "x" }, { status: 401 })),
    );
    render(<KeyGate onAccepted={vi.fn()} />);
    await userEvent.type(screen.getByLabelText("API key"), "wrong");
    await userEvent.click(screen.getByRole("button", { name: "Continue" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("This key isn't valid");
    expect(screen.getByLabelText("API key")).toHaveAttribute("aria-invalid", "true");
    expect(window.sessionStorage.getItem(KEY_STORAGE)).toBeNull();
  });
});

describe("Uploader", () => {
  it("checks files before upload, shows the data notice, and uploads", async () => {
    const fetchMock = vi.fn<(url: string, init: RequestInit) => Promise<Response>>(() =>
      Promise.resolve(Response.json({ batch_id: "b-new", parser: "pypdf", documents: [] }, { status: 202 })),
    );
    vi.stubGlobal("fetch", fetchMock);
    const uploaded = vi.fn();
    render(<Uploader api={new ApiClient("k")} parsers={parsers} onUploaded={uploaded} />);

    expect(screen.getByText("Summaries are sent to Google.")).toBeInTheDocument();
    expect(screen.getByRole("radio", { name: /Markdown/ })).toBeDisabled();
    const upload = screen.getByRole("button", { name: "Upload" });
    expect(upload).toBeDisabled();

    const input = screen.getByTestId("file-input");
    const big = new File([new Uint8Array(1500)], "big.pdf", { type: "application/pdf" });
    await userEvent.upload(input, big);
    expect(screen.getByText(/Too large/)).toBeInTheDocument();
    expect(upload).toBeDisabled();

    await userEvent.click(screen.getByRole("button", { name: "Remove big.pdf" }));
    await userEvent.upload(input, new File([new Uint8Array(10)], "ok.pdf", { type: "application/pdf" }));
    await userEvent.click(screen.getByRole("button", { name: "Upload" }));

    expect(uploaded).toHaveBeenCalledWith("b-new");
    const [url, init] = fetchMock.mock.calls[0] ?? [];
    expect(url).toBe("/api/v1/documents");
    const headers = init?.headers as Record<string, string>;
    expect(headers["Idempotency-Key"]).toMatch(/^[0-9a-f-]{36}$/);
    const form = init?.body as FormData;
    expect(form.get("parser")).toBe("pypdf");
    expect((form.getAll("files")[0] as File).name).toBe("ok.pdf");
  });

  it("shows the server's reason when an upload is refused", async () => {
    vi.stubGlobal("fetch", () =>
      Promise.resolve(
        Response.json(
          { code: "rate_limited", detail: "Too many uploads." },
          { status: 429, headers: { "retry-after": "12" } },
        ),
      ),
    );
    render(<Uploader api={new ApiClient("k")} parsers={parsers} onUploaded={vi.fn()} />);
    await userEvent.upload(screen.getByTestId("file-input"), new File(["%PDF"], "a.pdf", { type: "application/pdf" }));
    await userEvent.click(screen.getByRole("button", { name: "Upload" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Too many uploads. Try again in 12 seconds.");
  });
});

describe("PageStrip", () => {
  it("moves with the keyboard and keeps a single tab stop", async () => {
    const pages: number[] = [];
    const { rerender } = render(<PageStrip pageCount={5} current={1} onSelect={(p) => pages.push(p)} flagged={new Set([3])} />);
    const buttons = screen.getAllByRole("button");
    expect(buttons.filter((b) => b.tabIndex === 0)).toHaveLength(1);
    expect(screen.getByRole("button", { name: "Page 3, has a warning" })).toBeInTheDocument();
    buttons[0]?.focus();
    await userEvent.keyboard("{ArrowRight}");
    await userEvent.keyboard("{End}");
    expect(pages).toEqual([2, 5]);
    rerender(<PageStrip pageCount={5} current={5} onSelect={(p) => pages.push(p)} />);
    expect(screen.getByRole("button", { name: "Page 5" })).toHaveAttribute("aria-current", "page");
  });
});

describe("BatchView", () => {
  it("follows the batch live, announces changes and shows the result", async () => {
    const batchId = "01a253bf-7288-7d32-b132-3faa60deffcc";
    const encoder = new TextEncoder();
    let push!: (text: string) => void;
    let close!: () => void;
    const stream = new ReadableStream<Uint8Array>({
      start(controller) {
        push = (text) => {
          controller.enqueue(encoder.encode(text));
        };
        close = () => {
          controller.close();
        };
      },
    });
    const initial: BatchDetail = {
      batch_id: batchId,
      parser: "pypdf",
      status: "processing",
      counts: { queued: 1 },
      created_at: new Date().toISOString(),
      document_count: 1,
      last_event_id: "1-0",
      documents: [doc()],
    };
    const finished = doc({
      status: "completed",
      page_count: 2,
      summary: "A **short** summary.",
      warnings: ["pages_without_text:[2]"],
      updated_at: "2026-12-08T10:00:05.000Z",
    });
    vi.stubGlobal("fetch", (url: string) => {
      if (url.endsWith("/events")) return Promise.resolve(new Response(stream, { status: 200 }));
      if (url.includes("/pages")) {
        return Promise.resolve(
          Response.json({ document_id: "d1", status: "completed", content_format: "text", page_count: 2, offset: 0, limit: 10, pages: [{ page_number: 1, content: "First page <b>text</b>" }, { page_number: 2, content: "" }] }),
        );
      }
      return Promise.resolve(Response.json(finished));
    });

    render(<BatchView api={new ApiClient("k")} apiKey="k" batchId={batchId} onDeleted={vi.fn()} />);
    await act(async () => {
      push(`id: 1-0\nevent: snapshot\ndata: ${JSON.stringify(initial)}\n\n`);
      await Promise.resolve();
    });
    expect(await screen.findByRole("heading", { name: "report.pdf", level: 3 })).toBeInTheDocument();
    expect(screen.getAllByText("Waiting").length).toBeGreaterThan(0);

    await act(async () => {
      push(`id: 2-0\nevent: document\ndata: {"id":"d1","status":"parsing","updated_at":"2026-12-08T10:00:01.000Z"}\n\n`);
      await Promise.resolve();
    });
    expect(await screen.findByRole("status")).toHaveTextContent("report.pdf: Reading pages");

    await act(async () => {
      push(`id: 3-0\nevent: complete\ndata: ${JSON.stringify({ ...initial, status: "completed", documents: [finished] })}\n\n`);
      close();
      await Promise.resolve();
    });
    const summary = await screen.findByRole("region", { name: "Summary" });
    expect(within(summary).getByText("short").tagName).toBe("STRONG");
    expect(screen.getByText("Page 2: no text found.")).toBeInTheDocument();
    const page = await screen.findByText("First page <b>text</b>");
    expect(page.tagName).toBe("PRE"); // PyPDF text is shown literally
    expect(screen.getByRole("button", { name: "Page 2, has a warning" })).toBeInTheDocument();
  });
});
