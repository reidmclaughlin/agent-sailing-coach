# Sailing Guidance Agent — Architectural Rules

## Tech Stack & Dependencies
- **Language:** Python 3.11+
- **LLM SDK:** Use `google-genai` (`from google import genai`). Never use the deprecated `google-generativeai` library.
- **HTTP Client:** Use `httpx` or `requests` with explicit timeouts (10s max) for external marine APIs.
- **Validation:** Use `pydantic` models for all tool inputs, outputs, and normalized weather/tide payloads.

## Marine & Domain Standards
- **Coordinates:** Normalize all latitudes and longitudes to signed decimal degrees (e.g., `38.9737`, `-76.4811`) before passing to any tool or LLM context. Convert degrees-decimal-minutes (`38° 58.42' N`) at ingestion.
- **Time Zones:** Enforce ISO-8601 timestamps with explicit local timezone offsets (e.g., `America/New_York`) on all tide, current, and forecast outputs. Never pass naive timestamps to the model.
- **Tool Design:** Keep Python tool functions deterministic. Fetch, filter, and summarize raw API JSON in Python; return clean, structured text or Pydantic dumps to Gemini.

## Workflow Guardrails
- Never write implementation code in `src/` until a corresponding `spec.md` exists in `specs/` and its Implementation Plan has been approved.