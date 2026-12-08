# ADR-0012 — Default model: `gemini-3.5-flash-lite`

- **Status:** Accepted (product owner, 2026-12-08)
- **Supersedes:** the model named in the brief (`gemini-3.1-flash-lite`) as the *default*; FR-4 and ADR-0003 are annotated.

## Context

During the first live run of M5 (2026-12-08), every request to `gemini-3.1-flash-lite` returned `503 UNAVAILABLE` ("This model is currently experiencing high demand"). A direct `curl` confirmed it was the provider, not the app; the app behaved as designed (circuit open, lane paused, documents kept).

Testing the models available to the project's key with the app's settings (`thinkingLevel: minimal`):

| Model | Result |
|---|---|
| `gemini-3.1-flash-lite` | 503 (overloaded) |
| `gemini-3.5-flash-lite` | 200 |
| `gemini-flash-lite-latest` | 200 (moving alias) |
| `gemini-3.8-flash` | 400 (no `minimal` thinking level) |

With `gemini-3.5-flash-lite`, both samples completed in one call each, with summaries in the documents' languages (English and German) following the prompt's format.

## Decision

- The default `GEMINI_MODEL` is **`gemini-3.5-flash-lite`**: the same cost-oriented "lite" tier as the brief's model, one generation newer, and available.
- The model stays configurable. `gemini-3.1-flash-lite` can be set again with one line in `.env`.
- Moving aliases (`*-latest`) are not used as the default: results must be traceable to a model (`model` is stored with every summary).
- No automatic fallback model for now (considered: `GEMINI_FALLBACK_MODEL` on 503). Revisit if overloads recur.

## Consequences

- Summaries recorded before this change carry `model: gemini-3.1-flash-lite`; new ones `gemini-3.5-flash-lite`.
- Rate limits are per model: `GEMINI_RPM`/`TPM`/`RPD` must match AI Studio's limits for `gemini-3.5-flash-lite`.
- The M6 Gemini parser (ADR-0003) will be validated against this model; its PDF input and output limits are to be re-checked then.
