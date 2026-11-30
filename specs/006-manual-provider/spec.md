# Feature Spec 006: Manual Local Regatta Provider (`006-manual-provider`)

## 1. Goal

Add a first-class **`manual`** regatta provider (`ManualProvider`) that lets a user configure a regatta whose race documents (NOR, SIs, Amendments, Course Diagrams), race results, and optional fleet/scratch-sheet files are copied manually into configured folders on disk—and have them processed through the exact same downstream pipeline as YachtScoring (Markdown conversion, course diagram PNG rendering, schedule extraction, day-sliced standings, weather, NOAA tides/currents, boat tuning, competitor feedback, static HTML briefings, and Cloudflare Pages export).

Key principles:
- **Zero Web Scraping:** `ManualProvider` never launches Playwright or makes HTTP requests to a regatta site—even when `--refresh` is passed.
- **Full Pipeline Parity with YachtScoring:** Produces the exact same standardized on-disk artifacts (`overview.json`, `pdf/*.pdf`, `md/*.md`, `images/*.png`, `index.md`, `results/<regatta_id>_<Division>.md`, `fleet_entries.json`) so every downstream agent tool, renderer, and test contract works identically.
- **Configurable Source Folders + Zero-Config Defaults:** Works out-of-the-box with dedicated drop folders inside `regattas/<slug>/input/` (plus fallback to `regattas/<slug>/pdf/` and `regattas/<slug>/results/`), and also supports per-regatta folder overrides in `regattas/<slug>/manual_config.json` (relative or absolute paths anywhere on disk).
- **Automatic Change Detection:** Detects newly copied, modified, or removed input files via local SHA-256/mtime fingerprinting (`.manual_ingest_state.json`) so copying a new SI amendment or Day 2 results file into the folder is picked up automatically on the next run.

---

## 2. Configuration & Folder Contract

### 2.1 `regattas.csv` Row Format
Existing columns remain unchanged and backward-compatible:

```csv
regatta_id,name,provider,url,boat_class,boat_name
2026-club-spring,2026 Club Spring Series,manual,https://myclub.org/spring,J/105,Velvet Hammer
```

- `provider`: `"manual"` (case-insensitive; `"local"` accepted as an alias resolving to `ManualProvider`).
- `regatta_id`: Any non-empty slug/ID (letters, digits, hyphens, underscores); **not** restricted to digits.
- `url`: Optional reference URL displayed in `overview.json`, `index.md`, and briefings as the event/notice-board link (never scraped).
- `boat_class`, `boat_name`: Optional focus filters working identically to YachtScoring.

### 2.2 Default Folder Layout (`regattas/<slug>/`)
```text
regattas/<slug>/
├── manual_config.json             # Optional per-regatta config (custom folders, venue, notices)
├── input/                         # User-managed drop folders (never overwritten by agent)
│   ├── documents/                 # Copy NOR, SI, Amendments, Course Diagram PDFs / MD / TXT / HTML here
│   ├── results/                   # Copy race results (CSV, TSV, HTML, PDF, or MD) here
│   └── fleet/                     # Optional: copy scratch sheet / entry list (CSV, HTML, or JSON) here
├── pdf/                           # Normalized raw PDFs (mirrored from documents_dir for diagram rendering)
├── md/                            # Converted Markdown documents with YAML frontmatter
├── images/                        # Rendered course diagram PNGs (from pdf/)
├── results/                       # Standardized <regatta_id>_<Division>.md standings tables
├── feedback/                      # Optional per-boat debrief notes (unchanged)
├── overview.json                  # Synthesized EventPageMetadata
├── fleet_entries.json             # Optional normalized FleetEntriesResult
├── schedule.json                  # Extracted multi-day schedule (from md/)
├── index.md                       # Document manifest
└── briefings/                     # Generated JSON, Markdown, and standalone HTML briefings
```

- **Fallback behavior:** If `manual_config.json` does not set `documents_dir` and `input/documents/` does not exist (or has no supported files), `ManualProvider` falls back to scanning `regattas/<slug>/pdf/` directly. Likewise, if `input/results/` does not exist (or is empty), it falls back to existing `<regatta_id>_*.md` (or raw `.csv`/`.html`/`.pdf`) files in `regattas/<slug>/results/`.
- **Ignored files:** Dotfiles (`.DS_Store`, `.gitkeep`) and files starting with `_` (e.g., `_README.md`, `_template.csv`) are ignored in all input folders.

### 2.3 Optional `manual_config.json` Schema (`ManualRegattaConfig` Pydantic Model)
Stored at `regattas/<slug>/manual_config.json`:

```json
{
  "documents_dir": "input/documents",
  "results_dir": "input/results",
  "fleet_dir": "input/fleet",
  "event_url": "https://myclub.org/spring-series",
  "venue_name": "Annapolis Yacht Club",
  "venue_address": "Annapolis, MD",
  "notices": [
    "Check-in on VHF 72 before 11:30"
  ],
  "document_overrides": {
    "2026_Club_Notice.pdf": {
      "title": "Notice of Race",
      "category": "NOR"
    }
  }
}
```

Path resolution order for `documents_dir`, `results_dir`, and `fleet_dir`:
1. If absolute path -> use directly.
2. If relative and exists under `regatta_dir` -> use `regatta_dir / path`.
3. Else if exists relative to workspace/project root -> use `PROJECT_ROOT / path`.
4. Otherwise default to `regatta_dir / path`.

---

## 3. Ingestion & Processing Contracts

### 3.1 Race Documents (`ManualProvider.ensure_documents`)
Supported input extensions in `documents_dir`:
- **`.pdf`**:
  - Copied into `regattas/<slug>/pdf/<safe_stem>.pdf` (unless source is already inside `regattas/<slug>/pdf/`).
  - Converted to `regattas/<slug>/md/<safe_stem>.md` using existing `convert_pdf_to_markdown()` (`pymupdf4llm` + YAML frontmatter).
  - Course diagram PDFs (detected by `is_course_diagram_document()`) remain linked via `doc.pdf_path` so `extract_course_diagram_images()` renders PNGs into `regattas/<slug>/images/` identically to YachtScoring.
- **`.md`, `.txt`**:
  - Written to `regattas/<slug>/md/<safe_stem>.md` with standardized YAML frontmatter (preserving existing body; if an `.md` file already has YAML frontmatter, preserve `document_title`/`category`/`source_url` overrides).
- **`.html`, `.htm`**:
  - Parsed via `BeautifulSoup` (stripping `<script>`, `<style>`, `<noscript>`) into clean text/Markdown and written to `regattas/<slug>/md/<safe_stem>.md` with YAML frontmatter.
- **Classification & Disambiguation:**
  - Uses `document_overrides` from `manual_config.json` when present; otherwise `classify_document(title)` (`NOR`, `SI`, `AMENDMENT`, `OTHER`).
  - Disambiguates duplicate stems (`<stem>_2`, etc.) deterministically.
- **Change Detection & Refresh:**
  - Computes SHA-256 hash + file size of each input file and stores state in `regattas/<slug>/.manual_ingest_state.json`.
  - When `refresh=False`: only re-converts files that are new, modified, or missing their output `.md`; removes stale generated `.md` files whose source was removed from `documents_dir` (never deleting user files in `input/`).
  - When `refresh=True`: re-converts all files in `documents_dir` and rewrites `index.md`.
- **Manifest:** Writes `regattas/<slug>/index.md` via provider-aware `write_regatta_manifest()`.

### 3.2 Race Results (`ManualProvider.ensure_results`)
Supported input extensions in `results_dir`:
- **`.md`**:
  - Parsed via `parse_results_markdown_file()` (supports `# <Division>` heading + GFM pipe table, or multiple `# <Division>` sections in one `.md` file).
- **`.csv`, `.tsv`**:
  - Parsed deterministically via `csv.reader` / `csv.DictReader`.
  - If a `Division`, `Class`, or `Fleet` column exists, splits rows into separate per-division tables; otherwise derives the division name from the filename stem (stripping leading `<regatta_id>_` if present) or falls back to `regatta.boat_class` / `"All Entries"`.
- **`.html`, `.htm`**:
  - Parsed via `BeautifulSoup`:
    1. Detects YachtScoring single-table multi-division layout (spanning single-cell division header rows, matching `race_extract.py`).
    2. Otherwise parses standard HTML standings tables (Sailwave, ClubSpot, club exports), extracting division names from `<caption>` or nearest preceding `<h1>`–`<h4>` heading (falling back to filename stem).
- **`.pdf`**:
  - Extracts tables deterministically via `pymupdf` (`page.find_tables()`), falling back to Markdown table extraction via `pymupdf4llm` if needed.
  - Emits a clean non-fatal warning if a PDF contains no extractable tabular data (e.g., scanned image PDF).
- **Header Normalization & Standardized Output:**
  - Normalizes race column headers (`R1`, `Race 1`, `Race1`, `R-1` -> `R 1`, etc.) so `_RACE_COLUMN_RE` and `_slice_division_to_max_races()` in `src/tools/results.py` work identically to YachtScoring.
  - Writes standardized files via shared `write_division_results_markdown()` to `regattas/<slug>/results/<regatta_id>_<safe_division>.md`.
  - Tracks results input fingerprints in `.manual_ingest_state.json` so updated results files are re-parsed automatically without requiring `--refresh`.
  - Returns `load_results_from_directory(regatta.regatta_id, results_out_dir, provider="manual", results_url=...)`.

### 3.3 Optional Fleet Entries (`ManualProvider.ensure_fleet_entries`)
- Checks `fleet_dir` (default `regattas/<slug>/input/fleet/`) for `.json`, `.csv`, `.tsv`, `.html`, `.htm`:
  - `.json`: validates directly as `FleetEntriesResult`.
  - `.csv` / `.tsv`: parses columns (`Division`/`Class`, `Sail Number`/`Sail`, `Boat Name`/`Yacht Name`, `Owner`/`Skipper`, `Yacht Club`/`Club`, `Home Port`, `Boat Type`/`Type`, `Length`/`LOA`, `Rating`) into `FleetDivisionEntries`.
  - `.html` / `.htm`: delegates to `parse_yachtscoring_scratch_sheet_html()` (which handles both starting-sequence and generic entry tables with Sail/Boat/Skipper columns), rewriting `provider="manual"`.
- Caches normalized result to `regattas/<slug>/fleet_entries.json`.
- If no fleet input files exist (and no cached `fleet_entries.json`), returns an empty `FleetEntriesResult` with a concise informational warning and zero network activity.

### 3.4 Event Overview (`ManualProvider.fetch_event_overview`)
- Synthesizes `EventPageMetadata(provider="manual", ...)` from `manual_config.json` (if present), `regatta` CSV metadata, and the list of local documents in `documents_dir`.
- Writes `regattas/<slug>/overview.json` (refreshed whenever `manual_config.json` changes or `refresh=True`).
- Never scrapes the web.

---

## 4. CLI & Pipeline Integration

### 4.1 Manual Regatta Helper CLI (`src/manage_manual_regatta.py`)
Mirrors `src/manage_boats.py` ergonomics:
- `init`:
  ```bash
  .venv/bin/python src/manage_manual_regatta.py init \
    --regatta-id 2026-club-spring \
    --name "2026 Club Spring Series" \
    --boat-class "J/105" \
    --boat-name "Velvet Hammer" \
    --url "https://myclub.org/spring" \
    --venue "Annapolis Yacht Club, Annapolis, MD" \
    --add-to-csv
  ```
  - Optional `--docs-dir`, `--results-dir`, `--fleet-dir` flags to point `manual_config.json` at external directories.
  - Scaffolds `input/documents/`, `input/results/`, `input/fleet/` and writes `manual_config.json`.
- `sync`:
  ```bash
  .venv/bin/python src/manage_manual_regatta.py sync --regatta-id 2026-club-spring [--refresh]
  ```
  - Runs `ensure_documents`, `ensure_results`, `ensure_fleet_entries`, `fetch_event_overview`, and course-diagram detection standalone, printing a Rich summary table of ingested files and any warnings.

### 4.2 Existing CLI & Core Pipeline Updates
- `src/providers/registry.py` & `src/providers/__init__.py`: Register `"manual"` (and alias `"local"`) -> `ManualProvider`.
- `src/tools/documents.py`: Update `write_regatta_manifest()` to accept optional `event_url: str | None = None` so non-YachtScoring providers do not print hardcoded YachtScoring links.
- `src/tools/results.py`: Add `write_division_results_markdown()` helper used by `ManualProvider` (and future providers).
- `src/get_regatta_details.py`: Dispatch non-`yachtscoring` providers through `get_provider(regatta.provider).ensure_documents(...)` while keeping existing YachtScoring path backward-compatible.
- `src/agent/briefing_agent.py`: Make tool progress messages and source citations provider-aware (preserving `"race_extract.py"` wording for `yachtscoring` so existing tests pass untouched, while showing `manual` cleanly for manual regattas).

---

## 5. Acceptance Criteria

- [ ] `list_supported_providers()` includes `"manual"` and `get_provider("manual")` (and `"local"`) returns `ManualProvider`.
- [ ] `RegattaInput` accepts non-numeric `regatta_id` values when `provider="manual"` (while still enforcing digits-only for `yachtscoring`).
- [ ] `ManualProvider.ensure_documents()` converts `.pdf`, `.md`, `.txt`, and `.html` files from the configured `documents_dir` (defaulting to `input/documents/` with fallback to `pdf/`) into `md/*.md` with YAML frontmatter, mirrors PDFs into `pdf/`, writes `index.md`, and enables course diagram PNG extraction via `extract_course_diagram_images()`.
- [ ] Adding or updating a document in `documents_dir` is detected automatically on subsequent runs without requiring `--refresh`, and `--refresh` forces full local re-ingestion with zero network/Playwright calls.
- [ ] `ManualProvider.ensure_results()` ingests `.csv`, `.tsv`, `.md`, `.html`, and `.pdf` results from the configured `results_dir` into standardized `results/<regatta_id>_<Division>.md` files with normalized `R 1`, `R 2`, ... columns compatible with `filter_results_for_briefing()` and `_slice_division_to_max_races()`.
- [ ] `ManualProvider.ensure_fleet_entries()` parses optional manual `.csv`, `.html`, or `.json` scratch sheets into `fleet_entries.json`, and degrades gracefully with zero scraping when absent.
- [ ] `ManualProvider.fetch_event_overview()` synthesizes `overview.json` from `manual_config.json` + local docs with zero network calls.
- [ ] `src/manage_manual_regatta.py` supports `init` (scaffolding folders + `manual_config.json` + optional CSV update) and `sync` (standalone ingestion + Rich verification table).
- [ ] `src/get_regatta_details.py` processes `provider="manual"` rows cleanly via `ManualProvider`.
- [ ] End-to-end offline tests in `tests/test_manual_provider.py` cover document ingestion, course diagram rendering, multi-format results ingestion (CSV, HTML, MD, PDF) + day slicing, optional fleet entries, custom external folder paths in `manual_config.json`, incremental re-ingestion, CLI `init`/`sync`, and mocked `MorningBriefingAgent` runs (`pre_regatta`, `pre_day`, `end_of_day`), with the entire `pytest` suite passing with zero regressions.
- [ ] `README.md` and `HOW_TO_RUN.md` document how to configure and use the `manual` provider.
