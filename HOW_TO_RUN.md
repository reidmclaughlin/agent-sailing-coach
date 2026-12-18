# How to Run & Schedule the Regatta Morning Briefing Agent

This standalone operational guide provides ready-to-run CLI commands for every briefing type (`pre_regatta`, `pre_day`, `end_of_day`, `auto`, `all`) and templates for scheduling automated runs across multi-day and multi-weekend regattas.

---

## 1. Quick Setup Check

Before running the agent, confirm:

1. **Dependencies installed in `.venv`:**
   ```bash
   source .venv/bin/activate
   pip install -r requirements.txt
   ```
2. **API keys configured in `.env`:**
   ```bash
   export GEMINI_API_KEY="your-gemini-api-key-here"
   export OPENWEATHERMAP_API_KEY="your-openweathermap-onecall-4-key-here"
   # Optional: daily quota safety cap (default 900 to stay safely under the 1,000 calls/day free tier)
   export OPENWEATHERMAP_DAILY_LIMIT=900
   ```
   *(The script automatically loads `.env`—including `export KEY=VALUE` lines—so scheduled jobs do not need to manually `source .env`. If `OPENWEATHERMAP_API_KEY` is omitted, briefings still succeed with an explicit warning and 0 weather API calls.)*
3. **Target regattas and class focus configured in `regattas.csv`:**
   ```csv
   regatta_id,name,provider,url,boat_class,boat_name
   50577,2026/2027 AYC Frostbite Series 1,manual,https://www.yachtscoring.com/emenu/50577,J/105,Velvet Hammer
   ```
   - `provider` should be set to `manual` (automated YachtScoring scraping is no longer supported; save documents, entry lists, and results into `regattas/<slug>/input/`).
   - `boat_class` focuses the briefing's rules, amendments, checklist, and parsed standings strictly on that class (e.g., `J/105`).
   - Filling `boat_name` (e.g., `Velvet Hammer`, `Dragonfly`) highlights that boat's standing, automatically links its configuration from `boats/<boat_slug>/config.json`, isolates per-boat feedback/telemetry/plans, and writes its briefings into its own subfolder `regattas/<slug>/briefings/<boat_slug>/` (so multiple boats in the same regatta share NOR/SI/results/weather/course diagrams without overwriting each other's briefings or Quick-Tune pages). Leaving `boat_name` blank skips boat-config linking and writes directly into `regattas/<slug>/briefings/`.
   - When multiple boats share a regatta in `regattas.csv`, passing `--boat-name "Dragonfly"` filters the run to just that boat's row; omitting `--boat-name` generates briefings for every configured boat (sharing one local ingest & weather refresh across boats in the same regatta).

4. **Per-boat configuration & tuning guides (`boats/`):**
   ```bash
   # List configured boats and tuning guide cache status
   .venv/bin/python src/manage_boats.py list

   # Create a new boat config and convert/extract its PDF tuning guide once into boats/_cache/tuning_guides/
   .venv/bin/python src/manage_boats.py init \
     --boat-name "Velvet Hammer" \
     --boat-class "J/105" \
     --tuning-pdf working/DOYLEJ105TuningGuide.pdf \
     --sailmaker "Doyle Sailmakers" \
     --ingest

   # Preview deterministic wind-pattern & sail-selection matching for any wind scenario
   .venv/bin/python src/manage_boats.py preview \
     --boat-name "Velvet Hammer" \
     --boat-class "J/105" \
     --wind-start 8 --wind-end 15 --gust 20
   ```
   *(Boats carry their full sail inventory; sail/batten choices are selected dynamically based on forecast wind strength. Tuning guide PDFs are converted once via `pymupdf4llm` + Gemini Structured Outputs and cached by PDF SHA-256 hash.)*

- **Manage manual local regattas (`provider=manual`):**
  ```bash
  # Scaffold drop folders (input/documents, input/results, input/fleet) & manual_config.json
  .venv/bin/python src/manage_manual_regatta.py init \
    --regatta-id 2026-club-spring \
    --name "2026 Club Spring Series" \
    --boat-class "J/105" \
    --boat-name "Velvet Hammer" \
    --venue "Annapolis Yacht Club" \
    --add-to-csv

  # Optional: point to external folders with --docs-dir /path/to/docs --results-dir /path/to/results
  # After copying race docs (.pdf/.md/.txt/.html) and results (.csv/.tsv/.html/.pdf/.md), verify ingestion:
  .venv/bin/python src/manage_manual_regatta.py sync --regatta-id 2026-club-spring

  # Generate briefings (never scrapes the web, even with --refresh)
  .venv/bin/python src/morning_briefing.py --input regattas.csv --regatta-id 2026-club-spring --phase pre_regatta
  ```

---

## 2. Adding & Managing Boat Profiles (`boats/`)

> See [BOAT_SETUP_GUIDE.md](BOAT_SETUP_GUIDE.md) for the complete boat setup & regatta enrollment walkthrough (including one-command `manage_boats.py init --regatta-id ...`, `enroll`, per-boat feedback/telemetry folders, and deploy scripts).

Each boat competing in a regatta gets its own reusable profile under `boats/<boat_slug>/config.json` (keyed by `boat_name` and `boat_class` from `regattas.csv`). Multiple boats in the same regatta share downloaded NOR/SI documents, race results, weather, tides, and `courses_marks_diagrams.html`, while each boat gets its own tuning guide match and isolated folder under `regattas/<slug>/briefings/<boat_slug>/`.

### Step 1 — Create the boat profile & ingest its tuning guide PDF

**Option A — CLI helper (recommended):**
```bash
.venv/bin/python src/manage_boats.py init \
  --boat-name "Dragonfly" \
  --boat-class "J/105" \
  --tuning-pdf working/J105_TuningGuide_13xx_north.pdf \
  --sailmaker "North Sails" \
  --rig-gauge "Loos RT-10" \
  --ingest
```
Optional flags:
- `--hull-variant "New Scrim Boats"` — filter a guide that lists separate rig tables by hull construction (e.g., Doyle's `New Scrim Boats` vs `Old Pre-Scrim Boats`). Leave unset if not applicable.
- `--sail-number "USA 343"` — display sail number on the Quick-Tune Reference page.
- `--custom-notes "..."` — boat-specific rig calibration offsets or reminders.
- `--force` — overwrite an existing `boats/<boat_slug>/config.json`.

**Option B — Manual file edit:**
Copy `boats/_template/config.json` to `boats/<boat_slug>/config.json` and edit `boat_name`, `boat_class`, and `tuning_guide.pdf_path` (relative to the boat folder, project root, or absolute path). The first briefing run will auto-ingest the PDF if it isn't cached yet, or run:
```bash
.venv/bin/python src/manage_boats.py ingest --boat-name "Dragonfly"
```

### Step 2 — Add the boat to `regattas.csv`

```csv
regatta_id,name,provider,url,boat_class,boat_name
50577,2026/2027 AYC Frostbite Series 1,manual,https://www.yachtscoring.com/emenu/50577,J/105,Velvet Hammer
50577,2026/2027 AYC Frostbite Series 1,manual,https://www.yachtscoring.com/emenu/50577,J/105,Dragonfly
```

### Step 3 — Verify, preview, and run briefings

```bash
# Verify configured boats and tuning guide cache status
.venv/bin/python src/manage_boats.py list

# Preview wind-band, sail/batten, and pattern matching offline
.venv/bin/python src/manage_boats.py preview \
  --boat-name "Dragonfly" --boat-class "J/105" \
  --wind-start 8 --wind-end 15 --gust 20

# Generate Day 3 pre-race briefings for ALL boats in regattas.csv (shares one local ingest & weather refresh per regatta)
.venv/bin/python src/morning_briefing.py --input regattas.csv --phase pre_day --day 3 --refresh

# Or generate Day 3 pre-race for a single boat only
.venv/bin/python src/morning_briefing.py --input regattas.csv --phase pre_day --day 3 --boat-name "Dragonfly"
```

> **Static hull vs. dynamic sail selection:** Set `hull_variant` only for fixed physical hull differences. Sail and batten selection stays dynamic (`sail_selection_mode: "auto_by_wind"`): boats carry their full sail inventory and the matcher chooses rig/trim bands and sails from forecast **sustained** wind speed, while gusts drive on-water puff/lull trim adjustments.

---

## 3. Commands for Each Briefing Type

All commands below assume you are in `/home/reidm/ag/agent-sailing-coach`.

### A. Pre-Regatta Briefing (`pre_regatta`)
**When to run:** Days before Day 1 starts, or anytime major NOR/SI amendments are posted before the event.
```bash
.venv/bin/python src/morning_briefing.py \
  --input regattas.csv \
  --phase pre_regatta \
  --refresh
```
- **Outputs:** `regattas/<slug>/briefings/pre_regatta.{html,md,json}`
- **Includes:** Full multi-day race schedule, venue & decimal lat/lon, **daily weather outlook** from OpenWeatherMap One Call API 4.0 (`timeline/1day`), **entered fleet summary & boat roster** from your saved scratch sheet/registration file in `input/fleet/` (including starting sequence slot), course marks & embedded course diagrams, class-specific NOR/SI rules & amendments, VHF channel, safety/crew requirements, shore/docking rules, and pre-event preparation checklist. **No race results** are included (racing has not started).

---

### B. Morning / Pre-Day Briefing (`pre_day`)
**When to run:** Evening before or early morning of each race day (e.g., before leaving for the dock).

By explicit date and day number:
```bash
.venv/bin/python src/morning_briefing.py \
  --input regattas.csv \
  --phase pre_day \
  --date 2026-11-22 \
  --day 2 \
  --refresh
```

By day number only (automatically resolves the date from `schedule.json` / NOR/SIs):
```bash
.venv/bin/python src/morning_briefing.py \
  --input regattas.csv \
  --phase pre_day \
  --day 3
```
- **Outputs:** `regattas/<slug>/briefings/day_02_2026-11-22_pre_day.{html,md,json}`
- **Includes:** Target day schedule, **course information (marks list, course configurations from SI Attachment B, and rendered course diagram images)**, VHF announcement times (e.g., 11:30 starting location call), first warning time, expected races, active amendments, and interactive dock-out checklist.
- **Results rule:** **Day 1 `pre_day` includes no results.** Day $N$ `pre_day` ($N \ge 2$) includes cumulative `J/105` results **only from prior completed days (`Days 1..N-1`)** (e.g., Day 2 pre-race includes Day 1 results only).

---

### C. End-of-Day Recap (`end_of_day`)
**When to run:** After racing concludes for the day and provisional results have been saved locally into `regattas/<slug>/input/results/`.
```bash
.venv/bin/python src/morning_briefing.py \
  --input regattas.csv \
  --phase end_of_day \
  --date 2026-11-22 \
  --day 2 \
  --refresh
```
- **Outputs:** `regattas/<slug>/briefings/day_02_2026-11-22_end_of_day.{html,md,json}`
- **Results workflow (saved local files):** Open your regatta's cumulative results page in your browser (YachtScoring, Regatta Network, Sailwave, etc.) and **Save Page As HTML** (or export `.csv`/`.pdf`/`.md`) into `regattas/<slug>/input/results/`. The agent automatically detects new or updated files and parses them (including all completed races and throwout `TO` columns) into per-division `<regatta_id>_<Division>.md` files with zero web scraping.
- **Includes:** Fresh cumulative `J/105` standings parsed from the saved results HTML, race-by-race takeaways, throwout status, **competitor on-water feedback** (woven into **Race Day Summary** and rendered in **Competitor Feedback & On-Water Debrief**), time-sensitive post-race deadlines (protest & penalty acknowledgement email cutoffs, hearing postings), and next-day preview.
- **Results & feedback rule:** Day 1 `end_of_day` includes Day 1 results & feedback; Day $N$ `end_of_day` includes cumulative results through Day $N$ and Day $N$'s competitor feedback only (excluding any later days if backtesting).

#### Competitor Feedback Folder & Template (`regattas/<slug>/feedback/`)
Drop free-form `.md` or `.txt` boat-specific debrief notes into `regattas/<slug>/feedback/` using the naming pattern `day<N>-feedback-<boatname>.md` (e.g., `day3-feedback-velvethammer.md` or `day3-feedback-dragonfly.md`) or inside a per-boat subfolder `regattas/<slug>/feedback/<boat_slug>/day<N>-notes.md`. Copy `templates/feedback_template.md` (or `_feedback_template.md` inside the regatta's `feedback/` folder) for optional YAML frontmatter (`day`, `date`, `boat`, `sail_number`, `boat_class`, `author`) and structured race-by-race prompts—files starting with `_` or containing `template` are ignored automatically.
- **Strict per-boat isolation:** When `boat_name` is configured in `regattas.csv` (or `--boat-name`), only that boat's own debrief notes are loaded; one boat's debriefs are never shared with or used in another boat's briefing.
- **Post-race (`end_of_day`, Day $N$):** Incorporates that boat's Day $N$ feedback into both **Race Day Summary** and **Competitor Feedback & On-Water Debrief**.
- **Pre-race (`pre_day`, Day $N \ge 2$):** Incorporates **all of that boat's previous completed days' feedback (`Days 1..N-1`)** into **Previous Day Summary**, **Prior-Day Competitor Feedback & Lessons Learned**, and today's dock-out checklist.

---

### D. Auto-Selected Briefing (`auto`, default)
**When to run:** Ideal for automated daily schedules—the agent inspects the regatta's multi-day schedule and current local time to pick the right phase automatically:

| Timing Relative to Schedule | Phase Selected |
| --- | --- |
| `> 1` day before Day 1 | `pre_regatta` |
| Day before Day 1 (`eve`) | `pre_day` (Day 1) |
| Race day before `15:00` local | `pre_day` (that day) |
| Race day at/after `15:00` local | `end_of_day` (that day) |
| Between race days in a multi-day/weekend series | `pre_day` (next race day) |
| After the final scheduled race day | `end_of_day` (final day) |

Run for the current date and time:
```bash
.venv/bin/python src/morning_briefing.py \
  --input regattas.csv \
  --phase auto \
  --refresh
```

Simulate `auto` selection for any specific date/time:
```bash
# Morning of Race Day 2 -> generates day_02_2026-11-22_pre_day
.venv/bin/python src/morning_briefing.py \
  --input regattas.csv \
  --phase auto \
  --date 2026-11-22T08:00:00-05:00

# Evening of Race Day 2 -> generates day_02_2026-11-22_end_of_day
.venv/bin/python src/morning_briefing.py \
  --input regattas.csv \
  --phase auto \
  --date 2026-11-22T18:00:00-05:00
```

---

### E. Full Multi-Day Briefing Pack (`all`) & Schedule Preview (`--dry-run-schedule`)
Preview the complete planned schedule across every race day without generating briefings:
```bash
.venv/bin/python src/morning_briefing.py \
  --input regattas.csv \
  --phase all \
  --dry-run-schedule
```

Generate every briefing in the lifecycle (`pre_regatta` + `pre_day` & `end_of_day` for every race day):
```bash
.venv/bin/python src/morning_briefing.py \
  --input regattas.csv \
  --phase all
```

---

### F. Useful Overrides & Flags

```bash
# Target a single regatta row, highlight a specific boat, and show verbose per-step timings
.venv/bin/python src/morning_briefing.py \
  --input regattas.csv \
  --regatta-id 50577 \
  --phase pre_day \
  --date 2026-11-22 \
  --boat-class "J/105" \
  --boat-name "Patriot" \
  --refresh \
  -v

# Quiet mode (minimal output for unattended cron logs)
.venv/bin/python src/morning_briefing.py \
  --input regattas.csv \
  --phase auto \
  --refresh \
  -q

# Override Gemini model explicitly
.venv/bin/python src/morning_briefing.py \
  --input regattas.csv \
  --phase pre_day \
  --date 2026-11-22 \
  --model gemini-3.6-flash

# Replay / regenerate a past race day using its saved weather cache (0 weather API calls)
.venv/bin/python src/morning_briefing.py \
  --input regattas.csv \
  --phase pre_day \
  --day 2 \
  --boat-name "Velvet Hammer" \
  --as-of 2026-11-22T10:15:00-05:00
```

> **Caching & Weather Quota tip:** Omit `--refresh` when iterating quickly—already-downloaded NOR/SI Markdown files, `overview.json`, `schedule.json`, `.geocode_cache.json`, and `results/` are reused automatically. Weather forecasts from OpenWeatherMap One Call API 4.0 are saved locally at `regattas/<slug>/weather/owm_<date>.json` (sanitized raw JSON + normalized sailing data) and reused with **0 API calls** whenever the saved forecast is **≤ 1 hour old**; resolved alerts are cached in `regattas/.owm_alerts_cache.json`, and daily outbound calls are tracked in `regattas/.owm_usage.json` (default cap: 900/day). Weather runs automatically on `pre_day` (within 48h), `pre_regatta` (when Day 1 is within 48h), and `end_of_day` (next-day lookahead when the next race is within 24h). Always include `--refresh` on race morning and after racing so new amendments, fresh weather, and updated standings are fetched fresh.

---

## 4. Viewing Generated Briefings

Every run writes three formats per briefing plus standalone reference pages and HTML index hubs:

- **Master Hub (all regattas):** `regattas/index.html`
- **Per-Regatta Hub (all boats, phases & days):** `regattas/<slug>/briefings/index.html`
- **Shared Course Page (Page 2):** `regattas/<slug>/briefings/courses_marks_diagrams.html`
- **Per-Boat Folder (when `boat_name` is set, e.g. `velvet_hammer/`, `dragonfly/`):**
  - `regattas/<slug>/briefings/<boat_slug>/index.html` — boat-specific briefings hub
  - `regattas/<slug>/briefings/<boat_slug>/<stem>.html` — self-contained offline HTML (Page 1 briefing with matched rig/trim summaries, base shroud settings, embedded CSS, OpenStreetMap links, and interactive `localStorage` checklist)
  - `regattas/<slug>/briefings/<boat_slug>/quick_tune_reference.html` — full all-band Quick-Tune table & Base Rig Setup (fingerprinted and reused untouched across race days)
  - `regattas/<slug>/briefings/<boat_slug>/<stem>_tuning_patterns.html` — on-water Matched Tuning Guide Pattern Adjustments page
  - `regattas/<slug>/briefings/<boat_slug>/<stem>.md` — GitHub-Flavored Markdown
  - `regattas/<slug>/briefings/<boat_slug>/<stem>.json` — strict Pydantic `RegattaBriefing` structured JSON

Open in a browser on Linux:
```bash
xdg-open regattas/index.html
```

---

## 5. How to Schedule Automated Calls

### Option 1: Linux `cron` (`crontab -e`)

Open your user crontab:
```bash
crontab -e
```

#### Pattern A — Simple Auto-Phase Schedule (Works for Any Multi-Day Regatta)
Uses `--phase auto --refresh` twice a day so the agent automatically produces `pre_regatta`, `pre_day`, or `end_of_day` based on the schedule and clock:

```cron
PROJECT=/home/reidm/ag/agent-sailing-coach
PYTHON=/home/reidm/ag/agent-sailing-coach/.venv/bin/python
LOG=/home/reidm/ag/agent-sailing-coach/regattas/cron.log

# Morning check at 7:00 AM daily (produces pre_regatta before start, or pre_day on/before race days)
0 7 * * * cd $PROJECT && $PYTHON src/morning_briefing.py --input regattas.csv --phase auto --refresh >> $LOG 2>&1

# Post-race recap at 6:00 PM daily (produces end_of_day on race days after 15:00 cutoff)
0 18 * * * cd $PROJECT && $PYTHON src/morning_briefing.py --input regattas.csv --phase auto --refresh >> $LOG 2>&1
```

#### Pattern B — Weekly Series Schedule (e.g., Sunday-Only AYC Frostbite Series)
If racing is only on Sundays, limit cron runs to Friday evening + Sunday morning/evening:

```cron
PROJECT=/home/reidm/ag/agent-sailing-coach
PYTHON=/home/reidm/ag/agent-sailing-coach/.venv/bin/python
LOG=/home/reidm/ag/agent-sailing-coach/regattas/cron.log

# Friday 5:00 PM — Weekend pre-day briefing with fresh NOR/SI amendments
0 17 * * 5 cd $PROJECT && $PYTHON src/morning_briefing.py --input regattas.csv --phase auto --refresh >> $LOG 2>&1

# Sunday 7:30 AM — Race-morning update (catches morning amendments; SI changes post before 11:00)
30 7 * * 0 cd $PROJECT && $PYTHON src/morning_briefing.py --input regattas.csv --phase pre_day --refresh >> $LOG 2>&1

# Sunday 6:00 PM — End-of-day J/105 standings recap & Monday 11:00 AM protest deadline reminder
0 18 * * 0 cd $PROJECT && $PYTHON src/morning_briefing.py --input regattas.csv --phase end_of_day --refresh >> $LOG 2>&1
```

Monitor scheduled runs:
```bash
tail -f /home/reidm/ag/agent-sailing-coach/regattas/cron.log
```

---

### Option 2: `systemd` User Timer (Catches Up Missed Runs After Sleep/Reboot)

If your machine sleeps overnight, a `systemd` user timer with `Persistent=true` runs any missed morning briefing as soon as the laptop wakes up.

1. Create `~/.config/systemd/user/sailing-briefing.service`:
   ```ini
   [Unit]
   Description=Generate Regatta Morning/End-of-Day Briefing

   [Service]
   Type=oneshot
   WorkingDirectory=/home/reidm/ag/agent-sailing-coach
   ExecStart=/home/reidm/ag/agent-sailing-coach/.venv/bin/python src/morning_briefing.py --input regattas.csv --phase auto --refresh
   ```

2. Create `~/.config/systemd/user/sailing-briefing.timer`:
   ```ini
   [Unit]
   Description=Run Regatta Briefing at 07:30 and 18:00

   [Timer]
   OnCalendar=*-*-* 07:30:00
   OnCalendar=*-*-* 18:00:00
   Persistent=true

   [Install]
   WantedBy=timers.target
   ```

3. Enable and verify:
   ```bash
   systemctl --user daemon-reload
   systemctl --user enable --now sailing-briefing.timer
   systemctl --user list-timers sailing-briefing.timer
   journalctl --user -u sailing-briefing.service -n 50
   ```

---

### Option 3: Antigravity `/schedule` Automation

Inside Antigravity chat, you can also run `/schedule` to create an agent-driven recurring task—for example:
> Every Sunday at 7:30 AM and 6:00 PM, run `.venv/bin/python src/morning_briefing.py --input regattas.csv --phase auto --refresh` and summarize any new SI amendments or J/105 standings changes.

---

## 6. Hosting Per-Boat Static Bundles on Cloudflare Pages (Free HTTPS)

Each boat's briefings can be exported into its own completely isolated static bundle under `dist/<boat_slug>/` (containing only that boat's briefings, Forecast Timeline & Tides/Currents pages, Quick-Tune & Pattern Adjustments, referenced course diagram PNGs, and that boat's own feedback files — plus `robots.txt` and `_headers` with `X-Robots-Tag: noindex, nofollow`):

```bash
# 1. First-time Cloudflare login (opens browser once)
npx wrangler login

# 2. Export & deploy a single boat directly to its production Cloudflare Pages site
./scripts/deploy_velvet_hammer.sh   # → https://velvet-hammer-briefings.pages.dev
./scripts/deploy_dragonfly.sh       # → https://dragonfly-briefings.pages.dev

# Or export & deploy ALL configured boats in one command
.venv/bin/python src/export_boat_site.py --deploy

# Export local bundles only (no deploy)
.venv/bin/python src/export_boat_site.py
```

> **Stable crew URLs vs. preview hashes:** Cloudflare prints a unique preview hash URL on each upload (e.g. `https://f58f5e43.velvet-hammer-briefings.pages.dev`), while deploying to each project's configured production branch (`hosting.branch` in `boats/<boat_slug>/config.json`, currently `dev` for both projects) updates the permanent production URL (`https://velvet-hammer-briefings.pages.dev` and `https://dragonfly-briefings.pages.dev`) that you can bookmark or share with crew.

---

## 7. Quick Troubleshooting

- **Transient `503 UNAVAILABLE` from Gemini:** The agent fails fast (`attempts=2`) and automatically switches across Flash models (`gemini-3.6-flash` → `gemini-3.5-flash` → `gemini-3.7-flash` → `gemini-3.8-flash`). You can also pin a model explicitly with `--model <name>`.
- **Not seeing a new SI amendment or today's results:** Confirm the new file is copied into `regattas/<slug>/input/documents/` or `input/results/` (and does not start with `.` or `_`), then pass `--refresh` to force local re-conversion and refresh cached `schedule.json` / weather.
- **Want to inspect where time is spent:** Run with `-v` to see timestamped `[+X.Xs]` progress lines, live Stage 2 JSON streaming bytes, tool cache hits, and the end-of-run timing breakdown.
- **Run offline tests after editing `regattas.csv` or code:**
  ```bash
  .venv/bin/pytest -v
  ```
