# ADR-0004 — Leave the GPT-5 Mini parser out of scope

- **Status:** Accepted
- **Date:** 2026-12-07

## Context

The brief contradicts itself. The parser list names only PyPDF and Gemini, but the implementation details and the priority list mention a GPT-5 Mini (OCR) parser, which needs a paid OpenAI key.

## Decision

Product owner's decision: **leave it out.** The API accepts only `pypdf` and `gemini`.

## Consequences

- The `Parser` protocol and `ParserType` enum make adding it later a contained change: a new parser module, a new enum value, and a config key.
