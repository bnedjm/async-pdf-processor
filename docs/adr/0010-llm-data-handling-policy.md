# ADR-0010 — LLM data-handling policy

- **Status:** Accepted. Product-owner decision recorded 2026-12-07: **stay on the free tier for now.**
- **Date:** 2026-12-07

## Context

The Gemini API Additional Terms of Service (checked 2026-12-07; see <https://ai.google.dev/gemini-api/terms>) say:

- **Unpaid quota** (AI Studio, the free tier of the Gemini API): Google uses submitted content and generated responses to provide, improve and develop its products. **Human reviewers** may read and annotate inputs and outputs. Users are told **not to submit sensitive, confidential or personal information**.
- **EEA, Switzerland and the UK:** only **Paid Services** may be used when making API clients available to users there. The product owner is in Poland (EEA).
- **Rate limits** are per Google Cloud project and measured in RPM, input TPM and RPD; RPD resets at midnight Pacific time.

This app sends **every** document to Gemini for its summary, not just those parsed with Gemini.

## Decision

1. **Development and demos** may use the free tier, with public, non-sensitive sample PDFs only. The README and UI say so clearly.
2. **Production** uses either:
   - a **paid** AI Studio project (`GEMINI_BILLING=paid`, declared by the operator), or
   - **Vertex AI** (`GEMINI_BACKEND=vertex`, with an EU `VERTEX_LOCATION` for data residency).

   Startup **refuses** to enable LLM features in production otherwise. `LLM_ALLOW_UNPAID_IN_PRODUCTION=true` is an explicit, logged override for the operator.
3. **Transparency:** `/api/v1/parsers` returns a `data_notice` matching the backend and billing in use, and the UI shows it before upload.
4. **Minimisation:**
   - Only the PDF chunk or extracted text needed for each call is sent.
   - The Files API isn't used: data is sent inline, so no copies are stored on the provider side.
   - No user identifiers are included in prompts.
5. **Opt-out:** with no LLM configured, the system still works end to end with PyPDF, and summaries report `summarizer_unavailable`.

## Current operating decision (2026-12-07)

The product owner chose to **stay on the free tier for now**. Until that changes:

- Upload only public or non-sensitive documents. The UI and README notice says so explicitly.
- Run with `APP_ENV=development`, or with `APP_ENV=production` plus `LLM_ALLOW_UNPAID_IN_PRODUCTION=true`. Startup logs a warning each time with this override.
- **Trigger to revisit:** before the app is offered to anyone outside the team, or before any non-public document is processed. Under the terms above, EEA users require Paid Services. Switching is a configuration change (`GEMINI_BILLING=paid` or `GEMINI_BACKEND=vertex`), not a code change.

## Consequences

The demo works on the free tier. Production use stays within the provider's terms, with a clear path to paid AI Studio or Vertex. The policy is enforced in code (startup guards and the data notice), not left to people remembering it.
