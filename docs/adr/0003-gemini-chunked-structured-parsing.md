# ADR-0003 — Chunked, structured-output parsing with Gemini

- **Status:** Accepted
- **Date:** 2026-12-07

## Context

`gemini-3.1-flash-lite` (the default model when this was written; now `gemini-3.5-flash-lite`, [ADR-0012](0012-default-model-gemini-3-5-flash-lite.md)) accepts PDFs as input, with a 1,048,576-token input limit and a 65,536-token output limit. We need **per-page** Markdown with reliable page numbers. Sending a whole PDF in one call and asking for Markdown has three problems:

- Output for long documents can exceed the 65k output-token limit.
- Page boundaries in free-form output are unreliable.
- One failure means redoing the whole document.

## Decision

- **Split** the PDF locally (pypdf) into chunks of `GEMINI_PAGES_PER_CHUNK` pages (default 10), each a small standalone PDF sent inline. A chunk larger than the inline byte budget is halved until it fits.
- **Request structured output:** `response_mime_type=application/json` with a JSON schema `{pages:[{page_number, markdown}]}`.
- **Validate** the page count and numbering. If they're wrong, retry once, then fall back to one call per page for that chunk.
- **Settings:** temperature 0 and minimal thinking; the task is transcription.
- **Concurrency:** up to `GEMINI_CHUNK_CONCURRENCY` chunks per document at a time. A Redis-backed limiter caps requests per minute across all workers (free tier).

## Amendments (v2)

- Chunk planning (splitting the PDF) runs in the sandbox ([ADR-0007](0007-sandboxed-pdf-parsing.md)), because it parses untrusted bytes.
- `finish_reason` is handled explicitly:
  - `MAX_TOKENS` → split the chunk and retry.
  - Safety-type reasons → re-run one page at a time, recording which pages were blocked.
  - Details in [05 §7.2](../05-processing-pipeline.md#72-gemini-lane-parse_gemini).
- Calls go through the shared RPM, TPM and RPD buckets and the circuit breaker.
- The prompt version is recorded on the document.

## Consequences

**Benefits:**

- Page mapping is exact and enforced by the schema.
- Output stays far below the token limit.
- A failure only costs one chunk.

**Costs:**

- More requests for long documents. A 100-page PDF takes 10 requests, which uses more of the free tier's per-minute and per-day request budget. Chunk size is configurable to trade request count against output size.
