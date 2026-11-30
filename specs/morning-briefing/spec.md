# Feature Spec: Regatta Morning Briefing Agent (`morning-briefing`)

## 1. Goal
Build a Python CLI and standalone static HTML generator powered by the Gemini API (`google-genai`, using Function Calling and Structured Outputs) that ingests regattas from `regattas.csv`, gathers event documents and cumulative race results via an extensible provider architecture (starting with YachtScoring via `src/get_regatta_details.py` and `working/get-results/race_extract.py`), resolves venue coordinates to signed decimal latitude/longitude, and produces structured regatta briefings (`.json`, `.md`, `.html`) across the multi-day regatta lifecycle:

1. **Pre-Regatta (`pre_regatta`)** — Before the regatta starts
2. **Morning / Pre-Day (`pre_day`)** — Before each race day
3. **End-of-Day (`end_of_day`)** — At the end of each race day

---

## 2. Data Inputs & Schemas

### 2.1 Input File (`regattas.csv`)
UTF-8 CSV with required columns `regatta_id` and `name`, plus optional columns for multi-site extensibility and personalization:

```csv
regatta_id,name,provider,url,boat_class,boat_name
50577,2026/2027 AYC Frostbite Series 1,yachtscoring,,J/105,Patriot
```

- `provider` defaults to `"yachtscoring"` when omitted or blank.
- `regatta_id` must be digits-only for `yachtscoring`; non-empty alphanumeric/slug IDs are allowed for other providers.
- Existing 2-column `regattas.csv` files remain 100% supported.

### 2.2 Core Pydantic Models (`src/models/briefing.py`)
- `BriefingPhase = Literal["pre_regatta", "pre_day", "end_of_day"]`
- `VenueLocation`: normalized venue name, organizing authority, racing area, city/region, signed decimal `latitude` & `longitude`, `coordinate_source` (`"document" | "geocoded" | "unresolved"`), and `timezone`.
- `RaceDaySchedule`: `day_number`, `date` (`YYYY-MM-DD`), `day_of_week`, `first_warning_time`, `scheduled_races`, `notes`.
- `RegattaSummary`: regatta dates, schedule, venue with lat/lon, eligible classes, scoring/discards, official notice board URL.
- `LogisticsChecklist`: VHF channels, check-in/signals, safety/equipment, courses/marks, docking/parking/social, penalties/protests, time limits, amendment alerts.
- `DivisionStandingSummary`: division name, boat count, races completed, top boats, highlighted boat summary, key takeaways.
- `RegattaBriefing`: top-level structured output schema returned by Gemini and rendered to `.json`, `.md`, and `.html`, including ISO-8601 `generated_at` with explicit local timezone offset.

---

## 3. Provider & Tool Contracts

### 3.1 Extensible Provider Interface (`src/providers/`)
- `RegattaProvider` ABC with `event_url()`, `fetch_event_overview()`, `ensure_documents()`, and `ensure_results()`.
- `YachtScoringProvider` (`src/providers/yachtscoring.py`):
  - Uses `src/get_regatta_details.py` pipeline for NOR, SIs, and Amendments.
  - Uses `working/get-results/race_extract.py` (via `src/tools/results.py`) for cumulative results tables.
  - Scrapes event menu metadata from `emenu.cfm?eID=<id>` with local caching (`overview.json`).
- Provider registry (`src/providers/registry.py`) allows registering additional providers (e.g., Regatta Network, ClubSpot, Sailwave).

### 3.2 Gemini Function Calling Tools (`src/agent/briefing_agent.py`)
1. `get_regatta_overview()` — returns regatta identity, event URL, page overview metadata, and available document inventory.
2. `get_event_documents(categories)` — returns converted NOR/SI/Amendment Markdown content and any coordinates extracted directly from the documents (normalized to signed decimal degrees).
3. `get_race_results(division_filter)` — runs/reads `race_extract.py` outputs and returns structured division tables, boat counts, races completed, and standings.
4. `resolve_venue_coordinates(venue_query)` — converts DDM/DMS document coordinates or geocodes the venue via Nominatim (`httpx`, 10s timeout) to signed decimal lat/lon.

### 3.3 Multi-Day Lifecycle Scheduler (`src/briefing/scheduler.py`)
- `resolve_auto_briefing(race_days, as_of)` selects `pre_regatta`, `pre_day`, or `end_of_day` based on the regatta's schedule and reference datetime.
- `build_full_schedule(race_days)` builds the full sequence (`pre_regatta` + `pre_day` & `end_of_day` for every race day).

---

## 4. Output Structure

```text
regattas/
├── index.html
└── <regatta_id>_<sanitized_name>/
    ├── overview.json
    ├── index.md
    ├── pdf/
    ├── md/
    ├── results/
    └── briefings/
        ├── index.html
        ├── pre_regatta.{json,md,html}
        ├── day_01_YYYY-MM-DD_pre_day.{json,md,html}
        └── day_01_YYYY-MM-DD_end_of_day.{json,md,html}
```

---

## 5. Edge Cases & Constraints
- All latitudes/longitudes must be normalized to signed decimal degrees (`38.9737`, `-76.4811`) before entering LLM context or output schemas.
- All generated timestamps must use ISO-8601 with explicit local timezone offset.
- HTTP calls to external endpoints (document downloads, Nominatim geocoding) must enforce a strict `10s` timeout.
- Missing results (e.g., pre-regatta or before Day 1 finishes), scanned PDFs, or geocoding failures must surface explicit `data_warnings` rather than crashing or hallucinating data.
- `.env` loader must support both `KEY=VALUE` and `export KEY=VALUE` syntax.

---

## 6. Acceptance Criteria
- [ ] `src/morning_briefing.py` reads `regattas.csv` (supporting both 2-column and extended optional columns) and generates structured `.json`, `.md`, and standalone `.html` briefings.
- [ ] Agent uses `google-genai` with both Function Calling and Structured Outputs (`response_schema=RegattaBriefing`).
- [ ] `working/get-results/race_extract.py` is integrated via `src/tools/results.py` and used for standings/results summarization.
- [ ] Regatta briefings include racing dates, schedule, venue with normalized signed decimal lat/lon, and actionable next-day racer logistics.
- [ ] Multi-day regatta lifecycle supports `pre_regatta`, `pre_day`, `end_of_day`, `auto`, and `all` modes.
- [ ] Unit tests verify CSV parsing, DDM/DMS coordinate normalization, `race_extract.py` Markdown parsing, multi-day scheduling, mocked Gemini function calling + structured outputs, and standalone HTML/Markdown rendering.
