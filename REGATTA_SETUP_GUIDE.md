# Regatta Setup Guide — Providers, Folder Structure & Configuration Files

This guide explains how to set up a regatta for each supported provider in **Agent Sailing Coach**, details every folder and configuration/state file created on disk, and explains what each file is used for.

---

## 1. Supported Regatta Providers

Currently registered providers (see `src/providers/registry.py`):

| Provider Key | Best For | `regatta_id` Format | Where Docs & Results Come From | `--refresh` Behavior |
| --- | --- | --- | --- | --- |
| **`yachtscoring`** *(default)* | Events hosted on `yachtscoring.com` | Digits only (YachtScoring `eID`, e.g., `50577`) | Scraped automatically via Playwright (`emenu.cfm`, `event_documents`, `event_scratch_sheet`, `race_extract.py`) | Re-scrapes YachtScoring overview, PDFs, scratch sheet, results, and fresh weather |
| **`manual`** *(alias: **`local`**)* | Club websites, Regatta Network, ClubSpot, Sailwave, email-distributed NOR/SIs, or any event where you download files yourself | Any non-empty slug/ID (letters, digits, `-`, `_`, e.g., `2026-club-spring`) | Read from local folders you copy files into (zero web scraping / no Playwright) | Re-converts all local documents, results, and fleet files from disk (never scrapes the web) |

Both providers produce the **exact same normalized on-disk artifacts** (`overview.json`, `pdf/`, `md/`, `images/`, `results/`, `fleet_entries.json`, `schedule.json`), so scheduling, weather, NOAA tides/currents, boat tuning guides, competitor feedback, offline HTML briefings, and Cloudflare Pages export work identically.

---

## 2. Master Configuration File: `regattas.csv`

All regattas are registered in `regattas.csv` in the repository root (or any CSV passed via `--input`).

### Schema & Example

```csv
regatta_id,name,provider,url,boat_class,boat_name
50577,2026/2027 AYC Frostbite Series 1,yachtscoring,,J/105,Velvet Hammer
50577,2026/2027 AYC Frostbite Series 1,yachtscoring,,J/105,Dragonfly
2026-club-spring,2026 Club Spring Series,manual,https://myclub.org/spring,J/105,Velvet Hammer
```

| Column | Required | Purpose |
| --- | --- | --- |
| `regatta_id` | Yes | Unique event identifier. Must be digits only for `yachtscoring`; any non-empty slug is valid for `manual` / `local`. |
| `name` | Yes | Human-readable event title used in folder names and briefing headers. |
| `provider` | No | `yachtscoring` (default if blank), `manual`, or `local`. |
| `url` | No | Optional event/notice-board URL. For `yachtscoring`, overrides the default `emenu.cfm?eID=...` link. For `manual`, used **only as a display link** in briefings and manifests (never scraped). |
| `boat_class` | No | Focuses rules, fleet entries, and race results on this class/division (e.g., `J/105`). |
| `boat_name` | No | Highlights this boat in standings/entries, links its boat profile from `boats/<boat_slug>/config.json`, and isolates its generated briefings in `briefings/<boat_slug>/`. Multiple rows can share the same `regatta_id` for different boats. |

### How Folder Slugs Are Named

Each regatta gets a folder under `regattas/<slug>/` computed deterministically from `regatta_id` and `name`:
- Spaces become `_`
- Punctuation like `/ \ * ? : " < > | # ( )` is stripped
- Format: `<sanitized_regatta_id>_<sanitized_name>`

Examples:
- `50577` + `2026/2027 AYC Frostbite Series 1` → `regattas/50577_20262027_AYC_Frostbite_Series_1/`
- `2026-club-spring` + `2026 Club Spring Series` → `regattas/2026-club-spring_2026_Club_Spring_Series/`

---

## 3. Setting Up a YachtScoring Regatta (`provider=yachtscoring`)

### Step 1 — Find the Event ID (`eID`)
Open the event on YachtScoring and note the numeric ID in the URL (e.g., `https://www.yachtscoring.com/emenu.cfm?eID=50577` → `50577`).

### Step 2 — Add Row(s) to `regattas.csv`
```csv
regatta_id,name,provider,url,boat_class,boat_name
50577,2026/2027 AYC Frostbite Series 1,yachtscoring,,J/105,Velvet Hammer
```
*(Add one row per boat if you are generating isolated per-boat briefings for multiple boats in the same regatta.)*

### Step 3 — (Optional) Pre-Download Docs or Dry-Run the Schedule
```bash
# Optional: download NOR/SI/Amendment PDFs and convert to Markdown standalone
.venv/bin/python src/get_regatta_details.py --input regattas.csv

# Preview the extracted multi-day racing schedule without generating full briefings
.venv/bin/python src/morning_briefing.py --input regattas.csv --regatta-id 50577 --phase all --dry-run-schedule
```

### Step 4 — Generate Briefings
```bash
# Pre-regatta overview (includes Scratch Sheet fleet summary & course diagrams)
.venv/bin/python src/morning_briefing.py --input regattas.csv --regatta-id 50577 --phase pre_regatta --refresh

# Race-morning briefing
.venv/bin/python src/morning_briefing.py --input regattas.csv --regatta-id 50577 --phase pre_day --day 1 --refresh

# End-of-day recap (pulls cumulative standings via race_extract.py)
.venv/bin/python src/morning_briefing.py --input regattas.csv --regatta-id 50577 --phase end_of_day --day 1 --refresh
```
> **Caching tip:** Omit `--refresh` when iterating quickly so previously downloaded `md/`, `overview.json`, `fleet_entries.json`, and `results/` files are reused. Include `--refresh` on race morning and post-race so new SI amendments and updated standings are scraped fresh.

---

## 4. Setting Up a Manual Regatta (`provider=manual` / `local`)

Use `provider=manual` whenever you want to copy race documents, results, and optional entry lists into local folders yourself.

### Step 1 — Initialize the Regatta Folder & Config
Run the scaffold helper `src/manage_manual_regatta.py init`:

```bash
.venv/bin/python src/manage_manual_regatta.py init \
  --regatta-id 2026-club-spring \
  --name "2026 Club Spring Series" \
  --boat-class "J/105" \
  --boat-name "Velvet Hammer" \
  --url "https://myclub.org/spring" \
  --venue "Annapolis Yacht Club" \
  --venue-address "Annapolis, MD" \
  --notice "Check-in on VHF 72 before 11:30" \
  --add-to-csv
```

This creates `regattas/<slug>/input/{documents,results,fleet}/`, `regattas/<slug>/feedback/`, writes `regattas/<slug>/manual_config.json`, and appends the row to `regattas.csv`.

**Using external folders instead of `regattas/<slug>/input/`:**
Pass `--docs-dir`, `--results-dir`, and/or `--fleet-dir` (relative or absolute paths):
```bash
.venv/bin/python src/manage_manual_regatta.py init \
  --regatta-id 2026-club-spring \
  --name "2026 Club Spring Series" \
  --docs-dir ~/Downloads/spring-docs \
  --results-dir ~/Downloads/spring-results \
  --add-to-csv
```

### Step 2 — Copy Files Into the Configured Drop Folders

Files starting with `.` (e.g., `.DS_Store`) or `_` (e.g., `_README.md`, `_template.csv`) are ignored automatically.

#### A. Race Documents (`input/documents/` or configured `documents_dir`)
- **Supported formats:** `.pdf`, `.md`, `.txt`, `.html`, `.htm`
- **Auto-classification keywords** (or override per file in `manual_config.json`):
  - `Notice_of_Race` / `NOR` → `NOR`
  - `Sailing_Instructions` / `SI` / `SIs` → `SI`
  - `Amendment` / `Addendum` / `Change` → `AMENDMENT`
  - Anything else → `OTHER`
- **Course diagram auto-rendering:** Include `Diagram`, `Chart`, or `Graphic` (or `Course` + `Attachment`/`Map`/`Illustration`) in any course-diagram PDF filename (e.g., `SI_Attachment_B_Course_Diagrams.pdf`). Its pages will automatically render to PNGs in `regattas/<slug>/images/` and appear on the briefing's Courses & Marks page.

#### B. Race Results (`input/results/` or configured `results_dir`)
- **Supported formats:**
  - **`.csv` / `.tsv`** — Spreadsheet exports. If a `Division`, `Class`, `Fleet`, or `Section` column exists, rows are automatically split into separate per-division tables; otherwise the division name comes from the filename (e.g., `J105.csv` → `J105`) or `boat_class`.
  - **`.html` / `.htm`** — Saved YachtScoring cumulative results pages, Sailwave HTML exports, or standard club HTML tables.
  - **`.pdf`** — Tabular results PDFs (extracted deterministically via PyMuPDF table detection). If a PDF is a scanned image without tables, a warning is logged—export as CSV/HTML/MD instead.
  - **`.md`** — Markdown tables with `# <Division>` headings.
- **Race column normalization:** Headers such as `R1`, `R 1`, `Race 1`, or `R-1` are normalized to `R 1`, `R 2`, ... so day-slicing (`Days 1..N`) works identically to YachtScoring.

#### C. Optional Scratch Sheet / Entry List (`input/fleet/` or configured `fleet_dir`)
- **Supported formats:** `.csv`, `.tsv`, `.html`/`.htm` (saved YachtScoring or generic entry table), or `.json` (`FleetEntriesResult` schema).
- Completely optional—if omitted, `pre_regatta` briefings run cleanly with an informational note and zero web requests.

> **Fallback paths:** If you do not configure `manual_config.json` and leave `input/documents/` or `input/results/` unused, `ManualProvider` automatically falls back to scanning `regattas/<slug>/pdf/` and `regattas/<slug>/results/` directly.

### Step 3 — Verify Ingestion Offline
```bash
.venv/bin/python src/manage_manual_regatta.py sync --regatta-id 2026-club-spring
```
This runs document conversion, course diagram rendering, results parsing, fleet parsing, and overview synthesis locally and prints a summary table of everything detected (plus any warnings).

### Step 4 — Generate Briefings
```bash
# Verify extracted schedule from your local documents
.venv/bin/python src/morning_briefing.py --input regattas.csv --regatta-id 2026-club-spring --phase all --dry-run-schedule

# Generate briefings
.venv/bin/python src/morning_briefing.py --input regattas.csv --regatta-id 2026-club-spring --phase pre_regatta
.venv/bin/python src/morning_briefing.py --input regattas.csv --regatta-id 2026-club-spring --phase end_of_day --day 1
```

### Updating Docs or Results Mid-Regatta
Simply drop a new amendment PDF into `input/documents/` or overwrite/add Day 2 results in `input/results/` and re-run `morning_briefing.py`:
- `ManualProvider` tracks SHA-256 fingerprints in `.manual_ingest_state.json`, so **new, modified, or removed files are detected automatically** even without `--refresh`.
- If an amendment changes race dates or warning times, delete `regattas/<slug>/schedule.json` (or pass `--refresh`) so the schedule is re-extracted from the updated docs.
- Passing `--refresh` forces full local re-conversion and **never** triggers web scraping.

---

## 5. Folder Structure Overview

### Workspace Root & Shared Caches

```text
agent-sailing-coach/
├── .env                                # API keys (GEMINI_API_KEY, OPENWEATHERMAP_API_KEY)
├── regattas.csv                        # Master regatta & boat-focus roster
├── boats/                              # Reusable per-boat profiles & cached tuning guides
│   ├── _template/config.json           # Starter template for new boat profiles
│   ├── _cache/tuning_guides/           # SHA-256 cached Markdown + JSON tuning guides
│   └── <boat_slug>/config.json         # Boat profile (tuning guide, sail inventory, hosting)
├── dist/                               # Exported standalone per-boat static sites (Cloudflare Pages)
│   └── <boat_slug>/
└── regattas/                           # All regatta data & generated briefings
    ├── index.html                      # Master HTML hub linking every regatta
    ├── .geocode_cache.json             # Cached OpenStreetMap Nominatim venue lat/lon lookups
    ├── .owm_alerts_cache.json          # Cached OpenWeatherMap official weather alerts
    ├── .owm_usage.json                 # Daily OpenWeatherMap API call counter (quota safety)
    └── <slug>/                         # One folder per regatta (see below)
```

### Per-Regatta Folder (`regattas/<slug>/`)

```text
regattas/<slug>/
├── manual_config.json                  # [Manual only, optional] Folder paths, venue, notices, doc overrides
├── .manual_ingest_state.json           # [Manual only, auto] SHA-256 fingerprints of ingested input files
├── input/                              # [Manual only, user-managed] Drop folders (never modified by agent)
│   ├── documents/                      #   Copy NOR, SI, Amendments, Course Diagrams (.pdf/.md/.txt/.html)
│   ├── results/                        #   Copy race results (.csv/.tsv/.html/.pdf/.md)
│   └── fleet/                          #   Optional scratch sheet / entry list (.csv/.tsv/.html/.json)
│
├── pdf/                                # Raw race document PDFs (downloaded by YachtScoring or mirrored by Manual)
├── md/                                 # Converted Markdown race documents with YAML frontmatter
├── images/                             # Rendered course diagram PNGs (from course/diagram PDFs in pdf/)
├── index.md                            # Generated manifest listing all processed documents & warnings
├── overview.json                       # Cached event metadata (title, URL, header summary, notices)
├── schedule.json                       # Cached multi-day racing schedule extracted from NOR/SIs
├── fleet_entries.json                  # Cached entered boats & starting sequence (Scratch Sheet)
├── results/                            # Standardized cumulative standings (<regatta_id>_<Division>.md)
├── weather/                            # Cached OpenWeatherMap forecasts (owm_<YYYY-MM-DD>.json)
├── feedback/                           # User-managed per-boat on-water debrief notes
│   ├── _feedback_template.md           #   Optional starter template (ignored by loader)
│   └── <boat_slug>/day<N>-notes.md     #   Or day<N>-feedback-<boatname>.md at top of feedback/
└── briefings/                          # Generated briefing outputs
    ├── index.html                      #   Regatta briefing hub (all boats, phases, and days)
    ├── courses_marks_diagrams.html     #   Shared Page 2: courses, marks list, and diagram PNGs
    └── <boat_slug>/                    #   Per-boat isolated folder (when boat_name is set in regattas.csv)
        ├── index.html                  #     Boat-specific briefings hub
        ├── quick_tune_reference.html   #     Shared all-band Quick-Tune table & base rig setup
        ├── pre_regatta.{json,md,html}  #     Pre-regatta overview briefing
        ├── day_01_YYYY-MM-DD_pre_day.{json,md,html}
        ├── day_01_YYYY-MM-DD_pre_day_forecast_timeline.html
        ├── day_01_YYYY-MM-DD_pre_day_tides_currents.html
        ├── day_01_YYYY-MM-DD_pre_day_tuning_patterns.html
        └── day_01_YYYY-MM-DD_end_of_day.{json,md,html}
```

---

## 6. Configuration, Cache & Artifact File Reference

### User-Managed Configuration Files

#### 1. `regattas.csv`
- **Owner:** User (or updated via `manage_manual_regatta.py init --add-to-csv`)
- **Used for:** Declaring which regattas to process, which provider to use (`yachtscoring` vs `manual`), and which `boat_class` / `boat_name` to focus on.

#### 2. `regattas/<slug>/manual_config.json` *(Manual provider only, optional)*
- **Owner:** User (scaffolded by `manage_manual_regatta.py init`)
- **Used for:** Customizing input folder paths, providing event metadata/notices (since no website is scraped), and overriding auto-detected document titles or categories.
- **Full schema:**
  ```json
  {
    "documents_dir": "input/documents",
    "results_dir": "input/results",
    "fleet_dir": "input/fleet",
    "event_url": "https://myclub.org/spring-series",
    "venue_name": "Annapolis Yacht Club",
    "venue_address": "Annapolis, MD",
    "description": "Six-Sunday spring one-design series on Spa Creek and Severn River.",
    "notices": [
      "Check-in on VHF 72 before 11:30"
    ],
    "document_overrides": {
      "Club_Rules_2026.pdf": {
        "title": "Notice of Race",
        "category": "NOR",
        "source_url": "https://myclub.org/spring-series/nor.pdf"
      }
    }
  }
  ```
- **Path resolution order** for `documents_dir`, `results_dir`, and `fleet_dir`:
  1. Absolute path (including `~` home expansion)
  2. Relative to `regattas/<slug>/`
  3. Relative to the repository root
  4. Default under `regattas/<slug>/`

#### 3. `boats/<boat_slug>/config.json` *(Optional, linked via `boat_name` in `regattas.csv`)*
- **Owner:** User (created via `src/manage_boats.py init` or copied from `boats/_template/config.json`)
- **Used for:** Linking a boat's PDF tuning guide (`tuning_guide.pdf_path`), hull variant filter (`hull_variant`), rig gauge model, sail inventory, and optional Cloudflare Pages deployment target (`hosting`). Shared across all regattas that boat enters.

#### 4. `regattas/<slug>/feedback/*.md` *(Optional)*
- **Owner:** User (copy `templates/feedback_template.md`)
- **Used for:** Recording per-boat on-water observations after each race day. Automatically loaded into that boat's `end_of_day` debrief (Day `N`) and subsequent `pre_day` briefings (Days `1..N-1`), strictly isolated per boat.

---

### Auto-Generated Data & State Files (Inside `regattas/<slug>/`)

| File / Folder | Created By | Used For |
| --- | --- | --- |
| `pdf/*.pdf` | `YachtScoringProvider` (downloaded) or `ManualProvider` (mirrored from `documents_dir`) | Preserves original PDFs for `index.md` links and for rendering course diagram pages to PNGs via PyMuPDF. |
| `md/*.md` | `convert_pdf_to_markdown()` / `convert_text_or_html_to_markdown()` | Normalized Markdown race documents with YAML frontmatter (`regatta_id`, `regatta_name`, `document_title`, `category`, `source_url`). Read by Gemini tools for schedule extraction, rules, logistics, and coordinate extraction. |
| `images/*.png` | `extract_course_diagram_images()` | High-DPI PNG renderings of course-diagram/chart PDF pages embedded into `courses_marks_diagrams.html` and Markdown briefings. |
| `index.md` | `write_regatta_manifest()` | Human-readable audit manifest listing every ingested document, category, relative Markdown/PDF link, timestamp (with local timezone offset), and any conversion warnings (e.g., scanned image PDFs). |
| `overview.json` | `provider.fetch_event_overview()` | Cached `EventPageMetadata` (provider, event URL, title, header text, notice board highlights). Avoids re-scraping YachtScoring on repeat runs; synthesized from `manual_config.json` + local docs for manual regattas. |
| `schedule.json` | `MorningBriefingAgent.extract_schedule()` | Cached `RegattaScheduleExtraction` containing start/end dates, venue IANA timezone, and ordered `race_days` (day number, date, warning time, scheduled races). Drives `--phase auto`, `--day N`, weather targeting, and day-by-day results slicing. Can be hand-edited if needed; delete to force re-extraction. |
| `fleet_entries.json` | `provider.ensure_fleet_entries()` | Cached `FleetEntriesResult` (starting sequence + entered boats per division). Used to populate the Entered Fleet Summary on `pre_regatta` briefings without leaking race results. |
| `results/<id>_<Division>.md` | `race_extract.py` (YachtScoring) or `ManualProvider.ensure_results()` | Standardized Markdown standings tables (`# <Division>` + pipe table with normalized `R 1`, `R 2`, ... columns). Filtered by `boat_class`, highlighted by `boat_name`, and sliced to completed race counts per day. |
| `weather/owm_<date>.json` | `OpenWeatherMapProvider` | Cached OpenWeatherMap One Call 4.0 forecast for a race date (reused with 0 API calls when ≤ 1 hour old, or during `--as-of` replays). |
| `.manual_ingest_state.json` | `ManualProvider` | Internal SHA-256 fingerprint index of files in `documents_dir`, `results_dir`, and `fleet_dir` plus generated output filenames. Enables automatic incremental re-ingestion when you add, edit, or delete manual files. |
| `briefings/` | `write_briefing_outputs()` | Final structured JSON (`RegattaBriefing`), Markdown, and offline-friendly HTML briefings, companion pages (Forecast Timeline, Tides & Currents, Course Diagrams, Quick-Tune, Pattern Adjustments), and navigation hubs. |

---

### Root-Level Shared Cache Files (Inside `regattas/`)

| File | Used For |
| --- | --- |
| `regattas/index.html` | Master HTML index linking every generated regatta's briefing hub. |
| `regattas/.geocode_cache.json` | Caches OpenStreetMap Nominatim venue-to-lat/lon resolutions across regattas when coordinates aren't found directly inside NOR/SI documents. |
| `regattas/.owm_alerts_cache.json` | Caches OpenWeatherMap weather alerts to avoid duplicate API calls. |
| `regattas/.owm_usage.json` | Tracks daily outbound OpenWeatherMap API calls against `OPENWEATHERMAP_DAILY_LIMIT` (default `900`/day). |
