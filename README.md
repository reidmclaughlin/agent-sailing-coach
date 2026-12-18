# Agent Sailing Coach — Regatta Morning Briefing Agent

A Python CLI and standalone static HTML briefing generator powered by the **Gemini API (`google-genai`)** using **Function Calling** and **Structured Outputs**.

It reads target regattas from `regattas.csv`, ingests locally saved Notice of Race (NOR), Sailing Instructions (SI), Amendments, scratch sheets, and cumulative race results via the **`manual`** local-folder provider (zero web scraping), resolves venue coordinates to signed decimal latitude/longitude, pulls OpenWeatherMap One Call 4.0 weather and NOAA tides/currents, and outputs structured **JSON**, **Markdown**, and offline-friendly **standalone HTML** briefings across every phase of a multi-day regatta:

- **Pre-Regatta (`pre_regatta`)** — Full event overview before Day 1: dates, schedule, venue & decimal lat/lon, daily weather outlook (One Call 4.0 `timeline/1day`), entered fleet roster, rules, amendments, VHF channels, safety/crew requirements, shore/docking logistics, and preparation checklist.
- **Morning / Pre-Day (`pre_day`)** — Next-day race logistics before each race day: 15-minute weather forecast, NOAA tides & currents, warning signals, VHF announcement times, courses/marks, time limits, active amendments, prior standings entering the day (Day 2+), written race plan, and an interactive dock-out checklist.
- **End-of-Day (`end_of_day`)** — Post-race recap after each race day: division standings from your saved results files, plan execution review & Vakaros telemetry (for boat-specific briefings), protest & scoring-penalty filing deadlines, hearing schedule posting times, and next-day preview.

---

## Prerequisites & Setup

- **Python 3.11+**
- **Gemini API Key** from Google AI Studio

### 1. Create / activate virtual environment and install dependencies

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 2. Configure your Gemini API key

Add your key to `.env` in the repository root (both `KEY=VALUE` and `export KEY=VALUE` syntax are supported):

```bash
export GEMINI_API_KEY="your-api-key-here"
```

Optionally override the default Gemini model (`gemini-3.6-flash`; automatically fails over across Flash models on transient `503` spikes):

```bash
export GEMINI_MODEL="gemini-3.6-flash"
```

---

## Configuring `regattas.csv`

The CLI reads regattas from `regattas.csv` (or any CSV passed via `--input`).

### Schema & Example

```csv
regatta_id,name,provider,url,boat_class,boat_name
50577,2026/2027 AYC Frostbite Series 1,manual,https://www.yachtscoring.com/emenu/50577,J/105,Velvet Hammer
2027-viper-winter-series-1,2027 Viper Winter Series 1,manual,https://www.regattanetwork.com/event/31919,Viper,
```

| Column | Required | Description |
| --- | --- | --- |
| `regatta_id` | Yes | Unique event identifier (any non-empty slug or ID) |
| `name` | Yes | Human-readable regatta name |
| `provider` | Yes | Set to `manual` (or alias `local`) for locally copied drop folders (web scraping is not supported) |
| `url` | No | Optional display link for the event/notice-board page (never scraped) |
| `boat_class` | No | Optional division/class to highlight in logistics & standings (e.g., `J/105`, `Viper`) |
| `boat_name` | No | Optional boat name to highlight in standings **and** link a boat profile from `boats/<boat_slug>/config.json` (e.g., `Velvet Hammer`, `Dragonfly`). Multiple rows may share the same `regatta_id` for different boats. |

### Manual Local Regatta Setup (`provider=manual`)

Download or save your regatta's NOR/SI PDFs, browser-saved HTML/CSV results, and optional scratch sheet into local drop folders (see [REGATTA_SETUP_GUIDE.md](REGATTA_SETUP_GUIDE.md) for the full reference):

```bash
# 1. Scaffold drop folders + manual_config.json and add the row to regattas.csv
.venv/bin/python src/manage_manual_regatta.py init \
  --regatta-id 2026-club-spring \
  --name "2026 Club Spring Series" \
  --boat-class "J/105" \
  --boat-name "Velvet Hammer" \
  --url "https://myclub.org/spring" \
  --venue "Annapolis Yacht Club" \
  --add-to-csv
```

*(Pass `--docs-dir`, `--results-dir`, or `--fleet-dir` if you want to point `manual_config.json` at existing folders anywhere on disk.)*

2. **Copy your files into the drop folders:**
   - Race documents (`.pdf`, `.md`, `.txt`, `.html`) → `regattas/<slug>/input/documents/`
   - Race results (`.csv`, `.tsv`, `.html`, `.pdf`, `.md`) → `regattas/<slug>/input/results/`
   - Optional scratch sheet (`.csv`, `.html`, `.json`) → `regattas/<slug>/input/fleet/`

3. **Verify ingestion and run briefings as usual:**
```bash
# Verify converted docs, course diagram PNGs, and parsed results offline
.venv/bin/python src/manage_manual_regatta.py sync --regatta-id 2026-club-spring

# Run the Morning Briefing Agent (new/updated files in input/ are detected automatically)
.venv/bin/python src/morning_briefing.py --input regattas.csv --regatta-id 2026-club-spring --phase pre_regatta
```

---

## Adding & Managing Boat Profiles (`boats/`)

> For the complete step-by-step boat tracking guide (one-command setup, regatta enrollment, per-boat feedback & Vakaros telemetry folders, and Cloudflare Pages deploy scripts), see [BOAT_SETUP_GUIDE.md](BOAT_SETUP_GUIDE.md).

Each boat can have a reusable configuration stored under `boats/<boat_slug>/config.json` (keyed by `boat_name` and `boat_class` as defined in `regattas.csv`). When `boat_name` is set for a regatta row, pre-race briefings (`pre_day`) automatically link that boat's tuning guide PDF, match forecast sustained wind bands and wind patterns against the guide, and write that boat's briefings into its own subfolder (`regattas/<slug>/briefings/<boat_slug>/`).

### 1. Create a boat profile with the CLI (recommended)

```bash
.venv/bin/python src/manage_boats.py init \
  --boat-name "Dragonfly" \
  --boat-class "J/105" \
  --tuning-pdf working/J105_TuningGuide_13xx_north.pdf \
  --sailmaker "North Sails" \
  --rig-gauge "Loos RT-10" \
  --ingest
```

- `--ingest` converts the PDF once via `pymupdf4llm` (Markdown) + Gemini Structured Outputs (structured JSON) and caches both in `boats/_cache/tuning_guides/` keyed by the PDF's SHA-256 hash. Subsequent briefing runs reuse the cache with zero extraction calls.
- Optional flags: `--hull-variant "New Scrim Boats"` (if a guide splits rig numbers by hull build), `--sail-number "USA 343"`, `--custom-notes "..."`, `--force` (overwrite an existing `config.json`).

### 2. Or create/edit `boats/<boat_slug>/config.json` manually

Copy `boats/_template/config.json` to `boats/<boat_slug>/config.json` (folders starting with `_` or `.` are ignored automatically):

```json
{
  "boat_name": "Velvet Hammer",
  "boat_class": "J/105",
  "sail_number": "USA 303",
  "hull_construction": "",
  "tuning_guide": {
    "pdf_path": "working/DOYLEJ105TuningGuide.pdf",
    "sailmaker": "Doyle Sailmakers",
    "hull_variant": "New Scrim Boats",
    "sail_selection_mode": "auto_by_wind",
    "rig_gauge": "Loos Gauge",
    "custom_notes": ""
  },
  "sail_inventory": [
    "All-Purpose (AP) Sails",
    "Heavy Air Sails",
    "Class Radial Mainsail (Light & Heavy Top Batten)",
    "Roller Furling Class Jib",
    "Class Asymmetric Spinnaker"
  ],
  "polars_path": null,
  "notes": ""
}
```

| Field | Description |
| --- | --- |
| `boat_name`, `boat_class` | Matched case- and punctuation-insensitively against `regattas.csv` (`J/105` ↔ `j105`) |
| `tuning_guide.pdf_path` | Path to the tuning guide PDF (relative to the boat folder, project root, or absolute) |
| `tuning_guide.hull_variant` | Static hull/rig build filter when a guide lists separate tables (e.g., `New Scrim Boats` vs `Old Pre-Scrim Boats`); leave blank to show all |
| `tuning_guide.sail_selection_mode` | `auto_by_wind` (default): boats carry all sails/battens and the briefing chooses them dynamically from forecast sustained wind strength |
| `tuning_guide.rig_gauge` | Tension gauge model displayed in the briefing (e.g., `Loos RT-10`, `Loos #10`) |
| `tuning_guide.custom_notes` | Boat-specific rig offsets or setup reminders folded into pre-race suggestions |

### 3. Link the boat in `regattas.csv`

Add a row with the boat's `boat_class` and `boat_name` (multiple boats can share the same `regatta_id`):

```csv
regatta_id,name,provider,url,boat_class,boat_name
50577,2026/2027 AYC Frostbite Series 1,manual,https://www.yachtscoring.com/emenu/50577,J/105,Velvet Hammer
50577,2026/2027 AYC Frostbite Series 1,manual,https://www.yachtscoring.com/emenu/50577,J/105,Dragonfly
```

### 4. Inspect, re-ingest, or preview wind matching

```bash
# List all configured boats and tuning guide cache status
.venv/bin/python src/manage_boats.py list

# Re-extract a boat's tuning guide PDF after replacing or updating the PDF
.venv/bin/python src/manage_boats.py ingest --boat-name "Dragonfly" --refresh

# Dry-run wind-band & pattern matching for any wind scenario
.venv/bin/python src/manage_boats.py preview \
  --boat-name "Dragonfly" \
  --boat-class "J/105" \
  --wind-start 8 --wind-end 15 --gust 20
```

---

## Running the Morning Briefing Agent

> For a standalone copy-paste playbook covering every briefing type and automated scheduling (`cron`, `systemd` user timers, and `/schedule`), see [HOW_TO_RUN.md](HOW_TO_RUN.md).

### Auto-detect phase for today (`--phase auto`, default)

Automatically extracts the multi-day race schedule from the NOR/SIs and chooses `pre_regatta`, `pre_day`, or `end_of_day` based on the current local date and time:

```bash
.venv/bin/python src/morning_briefing.py --input regattas.csv
```

Simulate auto-detection for a specific date/time:

```bash
.venv/bin/python src/morning_briefing.py --input regattas.csv --phase auto --date 2026-11-15T17:00:00-05:00
```

### Generate a specific briefing phase

**1. Pre-Regatta briefing (before racing begins):**
```bash
.venv/bin/python src/morning_briefing.py --input regattas.csv --phase pre_regatta
```

**2. Morning / Pre-Day briefing (before a specific race day):**
```bash
.venv/bin/python src/morning_briefing.py --input regattas.csv --phase pre_day --date 2026-11-22
```
Or by day number:
```bash
.venv/bin/python src/morning_briefing.py --input regattas.csv --phase pre_day --day 2
```

**3. End-of-Day briefing (after racing finishes, parsing saved results in `input/results/`):**
```bash
.venv/bin/python src/morning_briefing.py --input regattas.csv --phase end_of_day --date 2026-11-15
```

**4. Full multi-day briefing pack (`--phase all`):**
Generates `pre_regatta` plus both `pre_day` and `end_of_day` briefings for every scheduled race day:
```bash
.venv/bin/python src/morning_briefing.py --input regattas.csv --phase all
```

### Preview the resolved multi-day schedule without generating briefings

```bash
.venv/bin/python src/morning_briefing.py --input regattas.csv --phase all --dry-run-schedule
```

### Filter by regatta, class, boat, or force local re-conversion & fresh weather

```bash
.venv/bin/python src/morning_briefing.py \
  --input regattas.csv \
  --regatta-id 50577 \
  --phase pre_day \
  --date 2026-11-22 \
  --boat-class "J/105" \
  --boat-name "Patriot" \
  --refresh
```

### Full CLI Options Reference

| Flag | Default | Description |
| --- | --- | --- |
| `--input` | `regattas.csv` | Path to the input CSV file |
| `--output-dir` | `regattas` | Root directory for extracted docs, results, and briefings |
| `--boats-dir` | `boats` | Root directory containing per-boat `config.json` files and tuning guide cache |
| `--regatta-id` | *(all rows)* | Process only a single `regatta_id` from the CSV |
| `--phase` | `auto` | One of `auto`, `pre_regatta`, `pre_day`, `end_of_day`, `all` |
| `--date` | *(now)* | Target race date (`YYYY-MM-DD`) or ISO datetime for `auto` |
| `--day` | *(auto)* | 1-based race day number (e.g., `--day 2`) |
| `--as-of` | *(now)* | ISO datetime simulating current time (useful for replaying past race days with cached weather) |
| `--boat-class` | *(from CSV)* | Override class/division focus |
| `--boat-name` | *(from CSV)* | Filter to a matching boat row in `regattas.csv`, or override boat name if not listed |
| `--refresh` | `false` | Re-convert local documents/results/fleet from disk and fetch fresh weather |
| `--model` | `gemini-3.6-flash` | Gemini model override (or set `GEMINI_MODEL` env var) |
| `--dry-run-schedule` | `false` | Print planned multi-day briefing schedule without calling briefing synthesis |
| `-v`, `--verbose` | `false` | Show detailed per-step diagnostics (tool arguments, per-model timings) |
| `-q`, `--quiet` | `false` | Suppress live progress spinners/logs and print only final output paths |

---

## Output Files & Viewing HTML Reports

All outputs are written under `regattas/` (or `--output-dir`):

```text
regattas/
├── index.html                                    # Master HTML hub linking all regattas
└── 50577_20262027_AYC_Frostbite_Series_1/
    ├── overview.json                             # Cached event overview metadata
    ├── schedule.json                             # Cached multi-day racing schedule
    ├── input/                                    # User drop folders (documents/, results/, fleet/)
    ├── pdf/                                      # Mirrored NOR, SI, Amendment PDFs
    ├── md/                                       # Converted Markdown documents
    ├── results/                                  # Normalized division standings Markdown
    ├── weather/                                  # Cached OpenWeatherMap One Call 4.0 forecasts & daily outlooks
    ├── feedback/                                 # Optional per-day competitor debrief notes
    └── briefings/
        ├── index.html                            # Regatta briefing hub (all boats, phases & days)
        ├── courses_marks_diagrams.html           # Shared Page 2: Course, Marks & Diagrams
        └── <boat_slug>/                          # Per-boat folder when boat_name is set (e.g., velvet_hammer/, dragonfly/)
            ├── index.html                        # Boat-specific briefings hub
            ├── quick_tune_reference.html         # Shared per-boat Quick-Tune Reference & Base Rig Setup
            ├── pre_regatta.{json,md,html}
            ├── day_03_2026-11-29_pre_day.{json,md,html}
            ├── day_03_2026-11-29_pre_day_tuning_patterns.html
            └── day_03_2026-11-29_end_of_day.{json,md,html}
```

Open `regattas/index.html` or any individual HTML briefing directly in any browser—each HTML briefing is completely self-contained (embedded CSS, interactive `localStorage` dock-out checklist, print-friendly layout, and OpenStreetMap links for the decimal lat/lon coordinates) and works offline at the dock.

---

## Companion Tools

- **Manage boat profiles & convert PDF tuning guides:**
  ```bash
  .venv/bin/python src/manage_boats.py list
  .venv/bin/python src/manage_boats.py init --boat-name "Dragonfly" --boat-class "J/105" --tuning-pdf working/J105_TuningGuide_13xx_north.pdf --ingest
  ```
- **Initialize or verify local regatta drop folders (`provider=manual`):**
  ```bash
  .venv/bin/python src/manage_manual_regatta.py init --regatta-id 2026-club-spring --name "2026 Club Spring Series" --add-to-csv
  .venv/bin/python src/manage_manual_regatta.py sync --regatta-id 2026-club-spring
  ```

---

## Adding Support for Other Regatta Sites

To support additional regatta management platforms (e.g., Regatta Network, ClubSpot, Sailwave, Manage2Sail):

1. Subclass `RegattaProvider` in `src/providers/<platform>.py` and implement:
   - `event_url(regatta)`
   - `fetch_event_overview(regatta, regatta_dir, refresh)`
   - `ensure_documents(regatta, regatta_dir, refresh)`
   - `ensure_results(regatta, regatta_dir, refresh)`
2. Register the provider in `src/providers/registry.py` via `register_provider("<platform>", MyProvider)`.
3. Set `provider` (and optionally `url`) for matching rows in `regattas.csv`.

---

## Running Automated Tests

All unit and mocked-agent tests run offline with zero API calls:

```bash
.venv/bin/pytest -v
```
