# Walkthrough: Regatta Morning Briefing Agent

## Overview

Built a Python CLI and standalone static HTML briefing generator (`src/morning_briefing.py`) powered by the **Gemini API (`google-genai`)** using **Function Calling** and **Structured Outputs**, along with a complete [README.md](README.md) explaining setup, configuration, and usage.

---

## Changes Made

### 1. Specification, Documentation & Dependencies
- **[specs/morning-briefing/spec.md](specs/morning-briefing/spec.md)**: Formal feature spec covering CSV schemas, provider interfaces, Gemini tools, multi-day lifecycle phases, and acceptance criteria.
- **[README.md](README.md)**: Complete usage guide covering environment setup, `regattas.csv` columns, CLI flags for all phases (`pre_regatta`, `pre_day`, `end_of_day`, `auto`, `all`), verbosity controls (`-v`/`-q`), viewing standalone HTML reports, adding new regatta providers, and running tests.
- **[requirements.txt](requirements.txt)**: Added `google-genai>=1.0.0`, `jinja2>=3.1.0`, and `rich>=13.9.0` (and installed `google-genai` in `.venv`).

### 2. Data Models (`src/models/`)
- **[src/models/regatta.py](src/models/regatta.py)**: Extended `RegattaInput` and `load_regattas_from_csv()` with optional `provider` (default `"yachtscoring"`), `url`, `boat_class`, and `boat_name` columns while maintaining 100% backward compatibility with 2-column `regattas.csv` files and existing tests.
- **[src/models/briefing.py](src/models/briefing.py)**: Defined Pydantic v2 schemas for Gemini Structured Outputs (`RegattaBriefing`, `RegattaSummary`, `VenueLocation`, `RaceDaySchedule`, `LogisticsChecklist`, `DivisionStandingSummary`, `RegattaScheduleExtraction`) and tool payloads (`EventPageMetadata`, `DivisionResultTable`, `ResultsExtractionResult`, `CoordinateMatch`).

### 3. Deterministic Tools & Extensible Providers (`src/tools/`, `src/providers/`)
- **[src/tools/coordinates.py](src/tools/coordinates.py)**: DDM (`38° 58.42' N`), DMS, and decimal coordinate parser/normalizer plus cached OpenStreetMap Nominatim venue geocoder with a strict `10s` `httpx` timeout.
- **[src/tools/results.py](src/tools/results.py)**: Adapter that directly loads and invokes [working/get-results/race_extract.py](working/get-results/race_extract.py), parses division Markdown tables into structured `DivisionResultTable` models, and supports class/boat filtering.
- **[src/providers/base.py](src/providers/base.py)**, **[src/providers/yachtscoring.py](src/providers/yachtscoring.py)**, **[src/providers/registry.py](src/providers/registry.py)**: Extensible `RegattaProvider` interface and registry starting with `YachtScoringProvider` (combining `src/get_regatta_details.py`, `race_extract.py`, and event page overview scraping with local caching).

### 4. Gemini Agent, Progress Feedback, Multi-Day Scheduler, Renderer & CLI
- **[src/agent/env.py](src/agent/env.py)**: `.env` loader supporting both `KEY=VALUE` and shell-style `export KEY=VALUE` syntax.
- **[src/agent/progress.py](src/agent/progress.py)**: `ProgressReporter` providing `[+X.Xs]` elapsed timestamps, live `rich.status` spinners in interactive TTYs (and unbuffered timestamped lines when piped), `-v`/`--verbose` and `-q`/`--quiet` controls, and per-stage timing summaries (`Schedule`, `Stage 1 LLM`, `Tools`, `Stage 2 JSON`, `Render`).
- **[src/agent/briefing_agent.py](src/agent/briefing_agent.py)**: Two-stage `google-genai` orchestrator:
  - **Stage 1 (Function Calling):** Executes `get_regatta_overview`, `get_event_documents`, `get_race_results`, and `resolve_venue_coordinates` with clear cache-hit vs. scraping status and per-tool timing summaries.
  - **Stage 2 (Streaming Structured Outputs):** Streams `response_schema=RegattaBriefing` JSON via `generate_content_stream(...)` with live KB-received progress updates and explicit local-timezone ISO-8601 timestamps.
  - **Fast 503 Failover:** Uses `types.HttpOptions(retry_options=types.HttpRetryOptions(attempts=2, initial_delay=0.5, max_delay=2.0))` with default model `gemini-3.6-flash` and automatic failover across `gemini-3.5-flash`, `gemini-3.7-flash`, and `gemini-3.8-flash` on transient `503 UNAVAILABLE` spikes.
- **[src/briefing/scheduler.py](src/briefing/scheduler.py)**: Multi-day lifecycle scheduler (`resolve_auto_briefing`, `build_full_schedule`, `resolve_explicit_request`, `briefing_filename_stem`).
- **[src/render/briefing_renderer.py](src/render/briefing_renderer.py)** & Jinja2 templates ([briefing.html.j2](src/render/templates/briefing.html.j2), [hub.html.j2](src/render/templates/hub.html.j2)): Outputs `.json`, `.md`, offline-ready standalone `.html` (with embedded CSS, OpenStreetMap decimal lat/lon links, and interactive `localStorage` racer checklist), per-regatta `briefings/index.html`, and master `regattas/index.html`.
- **[src/morning_briefing.py](src/morning_briefing.py)**: Rich CLI entry point supporting `--input`, `--output-dir`, `--regatta-id`, `--phase`, `--date`, `--day`, `--boat-class`, `--boat-name`, `--refresh`, `--model`, `--dry-run-schedule`, `-v`/`--verbose`, and `-q`/`--quiet`.

---

## Verification & Results

### Automated Unit & Mocked-Agent Tests
Ran `.venv/bin/pytest -v` covering [tests/test_get_regatta_details.py](tests/test_get_regatta_details.py) and [tests/test_morning_briefing.py](tests/test_morning_briefing.py):
- **Result:** **18 passed in 1.49s** (0 failures)
- Verified CSV backward compatibility & optional columns, provider registry, DDM/DMS/decimal coordinate conversion, mocked Nominatim geocoding + caching, `race_extract.py` Markdown table parsing & boat filtering, multi-day lifecycle scheduling, `.env` `export` parsing, mocked 2-stage Gemini Function Calling + Structured Outputs, Stage 2 chunked streaming + `503` model failover, `ProgressReporter` timing breakdown, and JSON/Markdown/HTML + hub rendering.

### Live End-to-End Verification (`regattas.csv` → eID `50577`)
Executed `.venv/bin/python src/morning_briefing.py --input regattas.csv --phase pre_regatta`:
- Gemini Function Calling invoked all 4 live tools:
  - `get_regatta_overview`
  - `get_event_documents` (read NOR, NOR Amendment 1, Sailing Instructions, SI Amendment 1)
  - `resolve_venue_coordinates` → resolved Annapolis Yacht Club to `38.97396, -76.48529` (`geocoded`)
  - `get_race_results` → ran `working/get-results/race_extract.py` live and extracted **10 divisions** (`ORC 1`, `ORC 2`, `PHRF`, `Cal 25`, `Harbor 20`, `J/105`, `J/22`, `J/30`, `J/80`, `Sonars`)
- Generated verified live outputs:
  - [pre_regatta.md](regattas/50577_20262027_AYC_Frostbite_Series_1/briefings/pre_regatta.md)
  - [pre_regatta.html](regattas/50577_20262027_AYC_Frostbite_Series_1/briefings/pre_regatta.html)
  - [pre_regatta.json](regattas/50577_20262027_AYC_Frostbite_Series_1/briefings/pre_regatta.json)
  - [briefings/index.html](regattas/50577_20262027_AYC_Frostbite_Series_1/briefings/index.html) & [regattas/index.html](regattas/index.html)
