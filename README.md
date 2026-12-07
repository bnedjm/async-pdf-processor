# async-pdf-processor

An asynchronous PDF processing service. Users upload PDFs, choose a parser (**PyPDF** for plain text or **Gemini 3.1 Flash-Lite** for Markdown), and get back the content of every page plus a summary of each file. It's built with FastAPI, Redis Streams, MinIO and Docker Compose, with a React frontend.

> **Status:** M0 (specs and plan) is done. Implementation starts with M1. See [`docs/07-implementation-plan.md`](docs/07-implementation-plan.md).

## Documentation

All specs, decision records and reviews are in [`docs/`](docs/README.md).

> **Data notice:** this project currently uses the **free tier** of the Gemini API. Google may use content sent to the free tier to improve its products, and human reviewers may read it. **Only upload public or non-sensitive documents.** See [ADR-0010](docs/adr/0010-llm-data-handling-policy.md).
