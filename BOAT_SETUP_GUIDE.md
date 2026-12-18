# Boat Setup & Regatta Tracking Guide

This guide explains how to set up a boat in **Agent Sailing Coach** and enroll it for isolated, boat-specific tracking at one or more regattas using `src/manage_boats.py`.

For setting up the regatta itself (NOR/SI documents, results, scratch sheets), see [REGATTA_SETUP_GUIDE.md](REGATTA_SETUP_GUIDE.md).

---

## 1. What Per-Boat Tracking Unlocks

When a boat is configured under `boats/<boat_slug>/config.json` and enrolled in `regattas.csv` with `boat_name` set, the agent automatically enables:

- **Isolated Briefings & Hub:** Writes all briefings to `regattas/<regatta_slug>/briefings/<boat_slug>/` with its own `index.html`, sharing common regatta NOR/SI/results/weather/course diagrams with other boats without mixing private coaching data.
- **Tuning Guide & Sail Selection:** Links the boat's tuning guide PDF, generates `quick_tune_reference.html`, and matches race-window sustained winds/gusts/shifts to rig tensions, sail choices, and on-water trim adjustments.
- **Written Race Plan & Plan Execution Review:** Morning (`pre_day`) briefings produce a boat-tailored Written Race Plan and Process Goals; post-race (`end_of_day`) briefings grade execution strictly against that boat's plan, results, debrief notes, and telemetry.
- **Per-Boat Debrief Feedback:** Loads notes strictly from `regattas/<regatta_slug>/feedback/<boat_slug>/` (never shared with other boats or generic briefings).
- **Per-Boat Vakaros Atlas Telemetry:** Ingests CSV race tracks from `regattas/<regatta_slug>/telemetry/<boat_slug>/` into end-of-day coaching analysis and track maps.
- **Bathymetry-Modeled Current Maps:** Enables course-area bathymetry current modeling for boat-specific pre-race briefings.
- **Private Static Hosting:** Exports a completely isolated bundle under `dist/<boat_slug>/` with `robots.txt` / `X-Robots-Tag: noindex, nofollow` and one-command Cloudflare Pages deployment.

> **Strict privacy isolation:** Competitor feedback, Vakaros telemetry, and Plan Execution Review are **strictly isolated per boat** and are never included in another boat's briefing or in a generic (`boat_name` blank) regatta briefing.

---

## 2. One-Command Setup Script (`src/manage_boats.py`)

### A. Brand-New Boat + Enroll in a Regatta (All-in-One)

Run `src/manage_boats.py init` to create the boat profile, optionally ingest its tuning guide PDF, configure Cloudflare Pages hosting + deploy script, add the boat's row to `regattas.csv`, and scaffold its isolated `feedback/`, `telemetry/`, and `briefings/` folders in one step:

```bash
.venv/bin/python src/manage_boats.py init \
  --boat-name "Velvet Hammer" \
  --boat-class "J/105" \
  --sail-number "USA 303" \
  --tuning-pdf working/DOYLEJ105TuningGuide.pdf \
  --sailmaker "Doyle Sailmakers" \
  --hull-variant "New Scrim Boats" \
  --rig-gauge "Loos Gauge" \
  --sail-inventory "All-Purpose (AP) Sails" "Heavy Air Sails" "Roller Furling Class Jib" "Class Asymmetric Spinnaker" \
  --cf-project velvet-hammer-briefings \
  --cf-branch dev \
  --create-deploy-script \
  --regatta-id 50577 \
  --ingest
```

**What this single command creates/updates:**
1. `boats/<boat_slug>/config.json` — Boat profile, tuning guide link, sail inventory, and Cloudflare Pages hosting target.
2. `boats/_cache/tuning_guides/<stem>_<sha>.{md,json}` — One-time converted Markdown + structured JSON tuning profile (when `--ingest` is passed).
3. `scripts/deploy_<boat_slug>.sh` — Executable one-command Cloudflare Pages deploy script (when `--create-deploy-script` is passed).
4. `regattas.csv` — Appends the boat's row inheriting the regatta's `name`, `provider`, and `url` from `--regatta-id` (idempotent; skips if already present).
5. Per-boat regatta tracking folders inside `regattas/<regatta_slug>/`:
   - `regattas/<regatta_slug>/feedback/<boat_slug>/` (plus `_feedback_template.md` copied from `templates/feedback_template.md`)
   - `regattas/<regatta_slug>/telemetry/<boat_slug>/`
   - `regattas/<regatta_slug>/briefings/<boat_slug>/`

*(If the boat does not have a tuning guide PDF yet, simply omit `--tuning-pdf` and `--ingest`. You can add a tuning guide later and run `src/manage_boats.py ingest --boat-name "..."`.)*

### B. Enroll an Existing Boat in Another Regatta

Once a boat already exists under `boats/<boat_slug>/config.json`, enroll it in any additional regatta with `enroll`:

```bash
.venv/bin/python src/manage_boats.py enroll \
  --boat-name "Velvet Hammer" \
  --regatta-id 2027-viper-winter-series-1
```

If `--regatta-id` is not yet in `regattas.csv`, also pass `--regatta-name "My Regatta"` (and optional `--regatta-url "https://..."`), or initialize the regatta first with `src/manage_manual_regatta.py init --add-to-csv`.

---

## 3. Boat Profile Reference (`boats/<boat_slug>/config.json`)

Example full configuration:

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
    "custom_notes": "Carries full sail inventory; select sails dynamically based on forecast wind strength."
  },
  "sail_inventory": [
    "All-Purpose (AP) Sails",
    "Heavy Air Sails",
    "Class Radial Mainsail (Light & Heavy Top Batten)",
    "Roller Furling Class Jib",
    "Class Asymmetric Spinnaker"
  ],
  "hosting": {
    "provider": "cloudflare_pages",
    "project_name": "velvet-hammer-briefings",
    "branch": "dev",
    "production_url": "https://velvet-hammer-briefings.pages.dev"
  },
  "polars_path": null,
  "notes": "Configured for J/105 racing using the Doyle Sailmakers J/105 Tuning Guide."
}
```

| Field | Required | Description |
| --- | --- | --- |
| `boat_name` | Yes | Boat name matched (case/punctuation-insensitively) against `regattas.csv`. |
| `boat_class` | Yes | Boat class matched against `regattas.csv` (e.g., `J/105`, `Viper 640`). |
| `sail_number` | No | Sail number shown in briefing headers and Quick-Tune Reference. |
| `hull_construction` | No | Optional static hull build note. |
| `tuning_guide.pdf_path` | If `tuning_guide` set | Path to the tuning guide PDF (relative to boat folder, repo root, or absolute). |
| `tuning_guide.hull_variant` | No | Static hull filter when a guide splits tables by hull build (leave blank for all). |
| `tuning_guide.sail_selection_mode` | No | `auto_by_wind` (default: dynamically chooses sails/battens from forecast sustained wind) or `all_suites`. |
| `tuning_guide.rig_gauge` | No | Tension gauge model displayed in briefings (e.g., `Loos RT-10`). |
| `hosting.project_name` | No | Cloudflare Pages project name (defaults to `<boat-slug>-briefings`). |
| `hosting.branch` | No | Cloudflare Pages production branch (default `main`). |
| `hosting.production_url` | No | Stable HTTPS URL (defaults to `https://<project_name>.pages.dev`). |

---

## 4. Managing Tuning Guides & Previewing Wind Matching

```bash
# List all configured boats and tuning guide cache status
.venv/bin/python src/manage_boats.py list

# Re-extract a boat's tuning guide PDF after replacing or updating the PDF
.venv/bin/python src/manage_boats.py ingest --boat-name "Velvet Hammer" --refresh

# Preview wind-band, sail/batten, and pattern matching offline for any wind scenario
.venv/bin/python src/manage_boats.py preview \
  --boat-name "Velvet Hammer" \
  --boat-class "J/105" \
  --wind-start 8 --wind-end 15 --gust 20
```

---

## 5. Adding Per-Boat Race-Day Tracking Data

### A. Post-Race Competitor Debrief Notes (`feedback/<boat_slug>/`)
Copy `regattas/<regatta_slug>/feedback/<boat_slug>/_feedback_template.md` to `day<N>-notes.md` (e.g., `day1-notes.md`) and fill in observations after racing:
- Loaded automatically into that boat's **Day N `end_of_day`** recap (Race Day Summary, Plan Execution Review, Competitor Feedback & On-Water Debrief).
- Carried forward automatically into that boat's **Day N+1 `pre_day`** briefing (Previous Day Summary, Prior-Day Lessons Learned, Strategic Considerations).
- Files starting with `_` or containing `template` are ignored automatically.

### B. Vakaros Atlas On-Water Telemetry (`telemetry/<boat_slug>/`)
Drop the boat's exported Vakaros Atlas `.csv` telemetry file into `regattas/<regatta_slug>/telemetry/<boat_slug>/` (and optionally pass `--telemetry-file` and `--race-times` on `end_of_day`):

```bash
.venv/bin/python src/morning_briefing.py \
  --input regattas.csv \
  --regatta-id 50577 \
  --boat-name "Velvet Hammer" \
  --phase end_of_day \
  --day 4 \
  --telemetry-file "regattas/50577_20262027_AYC_Frostbite_Series_1/telemetry/velvet_hammer/Robinson Atlas 12-6-2026.csv"
```

- Telemetry requires `--boat-name` targeting a single boat and is never processed for generic (`--shared-only`) briefings.
- Track map PNGs are written per-boat under `regattas/<regatta_slug>/images/<boat_slug>/` and rendered on `<stem>_telemetry.html`.

---

## 6. Generating Briefings & Deploying the Boat's Site

### Generate Briefings for Just This Boat
```bash
# Pre-regatta overview (includes daily weather outlook & fleet roster)
.venv/bin/python src/morning_briefing.py \
  --input regattas.csv \
  --regatta-id 50577 \
  --boat-name "Velvet Hammer" \
  --phase pre_regatta

# Race-morning briefing
.venv/bin/python src/morning_briefing.py \
  --input regattas.csv \
  --regatta-id 50577 \
  --boat-name "Velvet Hammer" \
  --phase pre_day \
  --day 1 \
  --refresh

# End-of-day recap
.venv/bin/python src/morning_briefing.py \
  --input regattas.csv \
  --regatta-id 50577 \
  --boat-name "Velvet Hammer" \
  --phase end_of_day \
  --day 1 \
  --refresh
```

### Export & Deploy the Boat's Isolated Static Site
```bash
# Export local static bundle only (writes to dist/<boat_slug>/)
.venv/bin/python src/export_boat_site.py --boat-name "Velvet Hammer"

# Export and deploy to Cloudflare Pages via the generated deploy script
./scripts/deploy_velvet_hammer.sh
```

---

## 7. Complete Per-Boat File & Folder Checklist

| Path | Purpose | Created By |
| --- | --- | --- |
| `boats/<boat_slug>/config.json` | Reusable boat profile, tuning guide, and hosting target | `manage_boats.py init` |
| `boats/_cache/tuning_guides/*.{md,json}` | SHA-256 cached tuning guide extraction | `manage_boats.py init --ingest` or `ingest` |
| `regattas.csv` | Links `(regatta_id, boat_class, boat_name)` | `manage_boats.py init --regatta-id` or `enroll` |
| `regattas/<regatta_slug>/feedback/<boat_slug>/` | Boat-private post-race debrief notes (`dayN-notes.md`) | `manage_boats.py init --regatta-id` or `enroll` |
| `regattas/<regatta_slug>/telemetry/<boat_slug>/` | Boat-private Vakaros Atlas CSV exports | `manage_boats.py init --regatta-id` or `enroll` |
| `regattas/<regatta_slug>/briefings/<boat_slug>/` | Isolated HTML/MD/JSON briefings & boat hub | `manage_boats.py` / `morning_briefing.py` |
| `regattas/<regatta_slug>/images/<boat_slug>/` | Boat-private telemetry track map PNGs | `morning_briefing.py` (`end_of_day`) |
| `scripts/deploy_<boat_slug>.sh` | One-command Cloudflare Pages export & deploy script | `manage_boats.py init --create-deploy-script` |
| `dist/<boat_slug>/` | Isolated static site bundle for crew sharing | `export_boat_site.py` |
