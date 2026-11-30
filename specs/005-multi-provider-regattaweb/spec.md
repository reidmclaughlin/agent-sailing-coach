# Feature Spec 005: Multi-Provider Regatta Support & RegattaWeb Integration (`005-multi-provider-regattaweb`)

## 1. Goal

Generalize the sailing coach pipeline's regatta ingestion layer so it cleanly supports multiple regatta management platforms beyond YachtScoring, and add first-class support for **RegattaWeb** (`regattaweb.org`) — including a reusable external notice board adapter for **Racing Rules of Sailing** (`racingrulesofsailing.org`).

Target reference regatta audited for this specification:
- **URL:** `https://www.regattaweb.org/events/2026-star-world-championship`
- **Event:** 2026 Star World Championship (Coral Reef Yacht Club, Biscayne Bay, Miami, FL · Nov 5–14, 2026 · 95 boats · 6 races)
- **Feasibility Verdict:** **Fully supported.** RegattaWeb serves complete SSR HTML (TanStack Start) with embedded `schema.org` `SportsEvent` JSON-LD and semantic DOM attributes — no headless Chromium/Playwright is needed for RegattaWeb or its linked Racing Rules of Sailing notice board.

Key architectural principles:
- **Clean Provider Separation:** Every regatta platform implements `RegattaProvider` (`src/providers/base.py`) and is registered in `src/providers/registry.py`. Downstream agent stages, weather, NOAA tides/currents, boat tuning, feedback, rendering, and Cloudflare Pages export remain 100% provider-agnostic.
- **Zero YachtScoring Leakage in Core Pipeline:** Remove remaining YachtScoring-specific strings, hardcoded URLs, and direct scraper imports from `src/get_regatta_details.py`, `src/tools/documents.py`, `src/tools/results.py`, `src/tools/fleet.py`, and `src/agent/briefing_agent.py`.
- **Composable Notice Board Adapters:** Separate *regatta hosting* (overview, entries, standings) from *external notice boards* (e.g., `racingrulesofsailing.org`), because regattas across RegattaWeb, ClubSpot, and club websites frequently delegate official NOR/SI/Amendment hosting to Racing Rules of Sailing.
- **Standardized On-Disk Cache Contracts:** All providers write uniform local artifacts (`overview.json`, `pdf/*.pdf`, `md/*.md`, `index.md`, `fleet_entries.json`, `results/<regatta_id>_<division>.md`) so caching, day-based race slicing, and offline regeneration work identically across providers.

---

## 2. Live Audit Reference (`2026-star-world-championship` & RegattaWeb)

Verified directly against live RegattaWeb pages on `2026-11-27`:

| Dimension | Finding on RegattaWeb |
| --- | --- |
| **Tech Stack & Access** | TanStack Start SSR React served via CloudFront (`HTTP 200`, no CAPTCHA or login wall). Works cleanly via `httpx` without Playwright. |
| **URL Pattern** | Canonical event base URL: `https://www.regattaweb.org/events/<slug>` with sub-routes `/results`, `/standings`, `/competitors`, `/notice-board`. |
| **Overview & Coordinates (`/events/<slug>`)** | Embeds `<script type="application/ld+json">` (`@type: "SportsEvent"`) containing `name`, `startDate`, `endDate`, `description`, `organizer`, `location.name`, `location.address`, and exact `location.geo.latitude` (`25.7323`) & `location.geo.longitude` (`-80.23258`). |
| **Notice Board (`/events/<slug>/notice-board`)** | Supports two hosting modes across live events:<br>1. **Native PDFs** hosted on `files.regattaweb.org/events/<uuid>/documents/<NOR\|SI\|AMENDMENT\|OTHER>/*.pdf` (verified on `2026-santa-maria-cup`, `2026-annapolis-yc-3-2-1-invitational`, `2027-bermuda-team-race-challenge`).<br>2. **External Official Notice Board** — `2026-star-world-championship` displays `Official notice board: https://www.racingrulesofsailing.org/documents/13956/event?name=2026-star-world-championship`. |
| **Racing Rules of Sailing (`racingrulesofsailing.org`)** | Default `curl` / `httpx` User-Agent receives `403 Forbidden`; sending a standard browser `User-Agent` header returns `200 OK` HTML with a clean Event Documents table (17 rows: NOR + Amendments #1/#2, SIs + Amendments #1/#2/#3, Notices to Competitors 01–04, Safety Plan, Official Protest Notices, plus Race/Protest Committee contacts). Document links (`/documents/<id>`) redirect directly to S3 `application/pdf` files (verified on `215878`, `215598`, `215839`, `215418`). Some rows are non-PDF external links (e.g., Standings link, Race Sense share link). |
| **Competitors (`/events/<slug>/competitors`)** | SSR anchor list (`/competitors/<person-slug>`) with all 95 teams: skipper, crew, age category (`Ex Grand Master`, `Grand Master`, `Master`, `Senior`, `U30`), nation (`ITA`, `USA`, ...), sail number (`ITA 8612`), and bow number (`Bow 12`). Note: Star boats do not use boat names — teams are identified by skipper/crew + sail/bow number. |
| **Standings (`/events/<slug>/standings`)** | SSR grid rows (not HTML `<table>`) using semantic attributes: `aria-label="Position N"`, `data-sail-number=""`, `[data-track-slot]` with `title="R1: 3 points"` / `title="R6: Did Not Finish, discarded"`, `[data-code-chip]` for penalty codes (`DNF`, `DNS`, `UFD`, `BFD`, `SCP`, `OCS`, `DSQ`), and net points. Includes 95 rows × 6 races (`R1`–`R6`). |
| **Daily Race Cards (`/events/<slug>/results`)** | Lists races grouped by racing day (`Day 1 · Mon, Nov 9` → `Race 1 11:55 AM`, etc.), providing authoritative race-date and per-day race count metadata. |
| **Disciplines Observed** | RegattaWeb hosts Fleet Racing (`2026-star-world-championship`), Match Racing (`2026-santa-maria-cup`, `2026-chicago-yacht-club-fall-match-race`), and Team Racing (`2027-bermuda-team-race-challenge`, `2026-annapolis-yc-3-2-1-invitational`). |

---

## 3. Data Inputs & `regattas.csv` Contract

### 3.1 CSV Format (`src/models/regatta.py`)
Existing columns remain unchanged and backward-compatible:
```csv
regatta_id,name,provider,url,boat_class,boat_name
50577,2026/2027 AYC Frostbite Series 1,yachtscoring,,J/105,Velvet Hammer
2026-star-world-championship,2026 Star World Championship,regattaweb,https://www.regattaweb.org/events/2026-star-world-championship,Star,USA 8538
```

### 3.2 Provider Auto-Detection & ID Rules
- When `provider` is explicitly provided, normalize to lowercase (`yachtscoring`, `regattaweb`, etc.).
- When `provider` is blank/omitted:
  - Infer from `url` host when `url` is supplied:
    - `regattaweb.org` → `"regattaweb"`
    - `yachtscoring.com` → `"yachtscoring"`
  - Otherwise default to `"yachtscoring"` (preserving existing CSV behavior).
- `regatta_id` validation per provider:
  - `yachtscoring`: digits only (unchanged).
  - `regattaweb`: non-empty URL slug (e.g., `2026-star-world-championship`); if `url` is supplied as `https://www.regattaweb.org/events/<slug>[/...]`, normalize the base event URL by stripping trailing sub-routes (`/results`, `/standings`, `/competitors`, `/notice-board`).
- `boat_name` column (and `--boat-name` CLI flag) supports highlighting by **boat name, skipper name, crew name, or sail number** (e.g., `USA 8538` or `Will Stout`), essential for one-design classes without yacht names.

---

## 4. Core Model & Tool Contracts

### 4.1 Model Extensions
- **`EventDocument` (`src/models/regatta.py`):**
  - Add optional `posted_date: str | None = None` (ISO `YYYY-MM-DD` when reported by a notice board) and persist it in converted Markdown YAML frontmatter so the agent knows which amendment/version is latest.
- **`EventPageMetadata` (`src/models/briefing.py`):**
  - Add optional structured metadata fields (all defaulting to empty/`None` for full backward compatibility):
    - `latitude: float | None = None`
    - `longitude: float | None = None`
    - `venue_name: str = ""`
    - `venue_address: str = ""`
    - `notice_board_url: str = ""`
- **`BoatEntry` (`src/models/briefing.py`):**
  - Keep existing fields (`sail_number`, `boat_name`, `owner_skipper`, `yacht_club`, `home_port`, `boat_type`, `length`, `rating`) and add optional `crew: str = ""`, `bow_number: str = ""`, `country: str = ""`, `category: str = ""`.

### 4.2 Shared Multi-Provider Infrastructure
- **`src/providers/base.py`:**
  - Move shared Markdown cache discovery/loading (`find_cached_md_dir`, `load_cached_markdown_documents`) out of `src/providers/yachtscoring.py` so every provider reuses the same cache logic.
- **`src/tools/documents.py`:**
  - Extract a shared `download_and_convert_documents(regatta, docs, regatta_dir, event_url=...) -> RegattaExtractionResult` helper used by all providers.
  - Update `download_document()`:
    - Include a standard browser `User-Agent` header (required by `racingrulesofsailing.org`).
    - Increase default HTTP timeout from `10.0s` to `25.0s` for large S3-hosted PDFs.
    - Inspect response `Content-Type` and `%PDF-` header bytes before saving; skip non-PDF responses cleanly with a non-fatal warning rather than writing corrupt `.pdf` files.
  - Update `write_regatta_manifest()` to accept `event_url: str` and write `- **Event Page ({provider}):** {event_url}` instead of hardcoding `https://www.yachtscoring.com/emenu.cfm?eID=...`.
- **`src/get_regatta_details.py`:**
  - Delegate `process_regatta()` through `get_provider(regatta.provider).ensure_documents(...)` so the standalone document CLI supports all registered providers.
- **`src/tools/results.py`:**
  - Add `write_division_results_markdown(regatta_id, division, headers, rows, results_dir) -> Path` so any provider writes standardized `<regatta_id>_<safe_division>.md` tables compatible with `parse_results_markdown_file()`, `load_results_from_directory()`, `_slice_division_to_max_races()`, and `filter_results_for_briefing()`.
- **`src/tools/fleet.py`:**
  - Update `filter_fleet_entries_for_briefing()` so `boat_name` matching checks `boat_name`, `owner_skipper`, `crew`, and `sail_number` (case-insensitive substring / normalized alphanumeric match).
- **`src/agent/briefing_agent.py`:**
  - Replace hardcoded `"YachtScoring"` / `"race_extract.py"` progress strings, tool descriptions, and source citations with `self.provider.provider_name`.
  - Update `resolve_venue_coordinates()` priority order:
    1. Coordinates extracted from NOR/SI documents (`self._doc_coordinates`),
    2. Provider-supplied coordinates from `EventPageMetadata` (`latitude`/`longitude`, e.g., RegattaWeb JSON-LD),
    3. OpenStreetMap Nominatim geocoding fallback.
  - Surface `meta.notice_board_url` in `get_regatta_overview()` so `RegattaSummary.official_notice_board_url` points to the authoritative notice board (e.g., Racing Rules of Sailing when delegated).

---

## 5. Reusable Racing Rules of Sailing Adapter (`src/tools/rros.py`)

Implements reusable notice board parsing for `racingrulesofsailing.org`:
- **`is_rros_notice_board_url(url: str) -> bool`**: Matches `racingrulesofsailing.org/documents/<id>/event` (and related event notice board URLs).
- **`parse_rros_notice_board_html(html: str, board_url: str) -> tuple[list[EventDocument], list[str]]`**:
  - Parses the Event Documents table rows (`Title`, `YYYY-MM-DD` posted date, `href`).
  - Retains `/documents/<doc_id>` links as `EventDocument` entries with resolved absolute `source_url`, `posted_date`, disambiguated `safe_stem`, and `classify_document(title)` category.
  - Skips external non-document links (such as back-links to RegattaWeb standings) without error.
  - Extracts Event Contacts (Race Committee, Protest Committee, Organizing Authority names & emails) into returned `notices` lines for overview enrichment.
- **`fetch_rros_notice_board(board_url: str) -> tuple[list[EventDocument], list[str]]`**:
  - Performs an `httpx` GET with browser `User-Agent` and timeout, returning discovered documents and notice lines.

---

## 6. `RegattaWebProvider` Contract (`src/providers/regattaweb.py`)

Registered in `src/providers/registry.py` under key `"regattaweb"` and exported from `src/providers/__init__.py`. Uses plain `httpx` + `BeautifulSoup` (no Playwright dependency).

### 6.1 `event_url(regatta) -> str`
- Returns normalized `https://www.regattaweb.org/events/<slug>` (stripping any trailing `/results`, `/standings`, `/competitors`, `/notice-board` path if passed in `regatta.url`).

### 6.2 `fetch_event_overview(regatta, regatta_dir, refresh=False) -> EventPageMetadata`
- Reuses `regatta_dir / "overview.json"` when `refresh=False`.
- Fetches `/events/<slug>`, `/events/<slug>/notice-board`, and `/events/<slug>/results`.
- Extracts:
  - `SportsEvent` JSON-LD: event name, start/end dates, description, organizer, venue name, postal address, `latitude`, `longitude`.
  - Header/summary text, discipline/class labels, and race-day headings from `/results` (`Day 1 · Mon, Nov 9 — Race 1 11:55 AM`, etc.).
  - External `notice_board_url` if `/notice-board` delegates to an external URL (e.g., `racingrulesofsailing.org`), otherwise `/events/<slug>/notice-board`.
  - Notice highlights (including RROS RC/Jury contacts or notice titles when available).

### 6.3 `ensure_documents(regatta, regatta_dir, refresh=False) -> RegattaExtractionResult`
- Reuses cached `md/*.md` when `refresh=False`.
- Fetches `/events/<slug>/notice-board`:
  1. Discovers any native PDFs under `files.regattaweb.org/events/.../documents/<CATEGORY>/...pdf` (using the document card title and URL category segment `NOR`/`SI`/`AMENDMENT`/`OTHER`).
  2. Checks for an external `Official notice board:` link; if it matches `is_rros_notice_board_url()`, invokes `fetch_rros_notice_board()` and merges the discovered documents.
- Runs shared `download_and_convert_documents()` to download PDFs into `pdf/`, convert to `md/`, and write `index.md`.

### 6.4 `ensure_fleet_entries(regatta, regatta_dir, refresh=False) -> FleetEntriesResult`
- Reuses `regatta_dir / "fleet_entries.json"` when `refresh=False`.
- Fetches `/events/<slug>/competitors` and parses each `/competitors/<person-slug>` entry row:
  - Skipper, Crew (`owner_skipper = "<Skipper> / <Crew>"` when crew present, plus `crew` field),
  - Sail number (`ITA 8612`), Bow number (`Bow 12`), Nation (`ITA`), Age/Sub-category (`Master`, `Grand Master`, etc.),
  - Division / Class name (e.g., `Star`, or per-class sections on multi-class events).

### 6.5 `ensure_results(regatta, regatta_dir, refresh=False) -> ResultsExtractionResult`
- Reuses cached `regatta_dir / "results/<regatta_id>_*.md"` when `refresh=False`.
- Fetches `/events/<slug>/standings` and parses each division's fleet standings rows:
  - Rank from `aria-label="Position N"`,
  - Skipper, Crew, Category, Sail number (`data-sail-number`), Bow number,
  - Race score columns `R1`, `R2`, ..., `RN` from `[data-track-slot]` (preserving discard parentheses like `(15)` and penalty codes like `DNF`, `DNS`, `UFD`, `BFD`, `SCP`, `OCS`, `DSQ`),
  - Trailing `Net` points column.
- Writes standardized Markdown via `write_division_results_markdown()` with headers `Pos | Sail | Bow | Skipper / Crew | Cat | R1 | R2 | ... | Net`, then returns `load_results_from_directory(...)` so `_slice_division_to_max_races()` works identically to YachtScoring.

---

## 7. Edge Cases & Guardrails

1. **Non-PDF Links on RROS:** Links like `"Race Sense share link"` or external website URLs on `racingrulesofsailing.org` must not create corrupt `.pdf` files; `download_document()` checks `Content-Type` / `%PDF-` magic bytes and records a clean warning or notice instead.
2. **Superseded NOR/SI Versions on RROS:** RROS often retains older versions alongside consolidated amended documents (e.g., `Notice of Race`, `Notice of Race with Amendment #1`, `Notice of Race with Amendment #2`). Frontmatter must include `posted_date`, and version filtering/deduplication behavior should follow the user's chosen policy (see Section 8).
3. **Classes Without Boat Names (e.g., Star):** `boat_name` focus in `regattas.csv` / CLI must match against sail number, skipper, and crew in both fleet entries and results tables.
4. **Multi-Class vs. Single-Class RegattaWeb Events:** Parsers must detect class/division sections dynamically rather than assuming a single class.
5. **Non-Fleet Disciplines (Match Racing & Team Racing):** On Match/Team Racing events where fleet `R1..RN` standings do not exist, `ensure_results()` must degrade gracefully with an explicit warning rather than crashing, while overview, documents, and competitors still succeed.
6. **Non-US Venues (e.g., Bermuda, Europe):** Weather (OpenWeatherMap) and JSON-LD coordinates work globally; NOAA CO-OPS tides/currents degrade gracefully when no NOAA station is nearby.
7. **HTTP Resilience & Bot-Friendly Headers:** Use explicit timeouts and standard browser `User-Agent` headers; never attempt to bypass CAPTCHAs or auth walls — fail gracefully with explicit `warnings`.

---

## 8. Open Decisions (To Confirm Before Implementation)

1. **Superseded NOR/SI Versions on RROS:** Download only the latest consolidated NOR/SI versions (plus all Notices to Competitors / Safety Plan / Jury notices) to conserve LLM context and avoid contradictory rules, *or* download every PDF and rely on `posted_date` frontmatter?
2. **Initial Provider Scope:** Implement the multi-provider refactor + `regattaweb` + reusable `rros` notice board adapter first, or include additional providers (e.g., Regatta Network, ClubSpot, standalone RROS) in the same pass?
3. **`regattas.csv` Integration:** Keep root `regattas.csv` unchanged and test Star Worlds via a separate CSV, or add a `2026-star-world-championship` entry directly?

---

## 9. Acceptance Criteria

- [ ] `RegattaInput` infers `provider` from `url` when blank (`regattaweb.org` → `"regattaweb"`, `yachtscoring.com` → `"yachtscoring"`), validates slug IDs for `regattaweb`, and preserves existing YachtScoring CSV behavior.
- [ ] `list_supported_providers()` includes `"regattaweb"` and `get_provider("regattaweb")` returns `RegattaWebProvider`.
- [ ] `src/get_regatta_details.py`, `src/tools/documents.py`, `src/tools/results.py`, and `src/agent/briefing_agent.py` contain no hardcoded YachtScoring URLs or provider-specific labels when running non-YachtScoring regattas.
- [ ] `RegattaWebProvider.fetch_event_overview()` parses `SportsEvent` JSON-LD including exact `latitude`/`longitude`, and `resolve_venue_coordinates()` uses provider-supplied coordinates ahead of Nominatim geocoding.
- [ ] `RegattaWebProvider.ensure_documents()` supports both native `files.regattaweb.org` PDFs and delegated `racingrulesofsailing.org` notice boards via `src/tools/rros.py`, cleanly handling non-PDF links and browser `User-Agent` requirements.
- [ ] `RegattaWebProvider.ensure_fleet_entries()` parses all competitors from `/competitors`, and `filter_fleet_entries_for_briefing()` matches by boat name, skipper, crew, or sail number.
- [ ] `RegattaWebProvider.ensure_results()` parses fleet standings from `/standings` (including discards `(15)` and penalty codes `DNF`/`DNS`/`SCP`/`UFD`), writes standardized `<regatta_id>_<division>.md` tables, and works cleanly with `_slice_division_to_max_races()`.
- [ ] Unit tests (`tests/test_regattaweb_provider.py`) and the full existing `pytest` suite pass with zero regressions.
- [ ] Live smoke test against `https://www.regattaweb.org/events/2026-star-world-championship` succeeds for document download, schedule dry-run, `pre_regatta`, and `end_of_day` briefings.
