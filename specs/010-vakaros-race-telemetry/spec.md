# Feature Spec 010: Vakaros Atlas Post-Race Telemetry Integration (`010-vakaros-race-telemetry`)

## 1. Goal

Incorporate high-frequency Vakaros Atlas GPS/IMU race telemetry CSV logs into post-race (`end_of_day`) briefings so skippers, tacticians, and coaches get an objective record of what actually happened on the water — combining a concise **Page 1 summary** and **Plan Execution Review** evidence with a dedicated interactive **Telemetry & Track Analysis** detail page (`<stem>_telemetry.html`).

---

## 2. Storage, Discovery, Privacy & Optional Sidecar Contract

### 2.1 Per-Boat Directory & Strict Privacy Isolation
- Canonical per-boat directory: `regattas/<regatta_slug>/telemetry/<boat_slug>/` (matching `feedback/<boat_slug>/`).
- Raw Vakaros CSV exports (e.g., `Robinson Atlas 12-6-2026.csv`) may be placed directly inside `telemetry/<boat_slug>/` without renaming.
- **Strict per-boat isolation:**
  - Telemetry is loaded **only** on `end_of_day` briefings when `boat_name` is configured.
  - Only `regattas/<slug>/telemetry/<boat_folder_slug(boat_name)>/` is searched (or an explicit CLI `--telemetry-file` path). Sibling boat folders are never read.
  - Boat-agnostic (`boat_name is None`), `pre_regatta`, and `pre_day` briefings NEVER load telemetry.
  - `src/export_boat_site.py` copies referenced telemetry track PNGs only into that boat's bundle and strictly excludes any briefing carrying `race_telemetry` from shared/generic regatta exports.

### 2.2 Automatic Date Matching
- Each candidate `.csv` file's header is verified to contain Vakaros Atlas columns (`timestamp`, `latitude`, `longitude`, `sog_kts`, `cog`, `hdg_true`, `heel`, `trim`; flexible case/alias matching supported).
- First and last `timestamp` values are parsed as timezone-aware UTC/offset datetimes and converted to the regatta's IANA venue timezone (e.g., `America/New_York`).
- A file matches when its local recording date equals `target_date` (or when explicitly supplied via `--telemetry-file`). Future-date telemetry is strictly excluded.

### 2.3 Optional Sidecar Override (`<csv_stem>.json` or `<csv_stem>.meta.json`)
An optional JSON sidecar placed next to the CSV (same stem: `<csv_stem>.meta.json` or `<csv_stem>.json`) may override auto-detected race windows, course names, target speed, or notes when postponements, general recalls, or non-standard drop marks occur:

```json
{
  "boat_name": "Velvet Hammer",
  "date": "2026-12-06",
  "target_speed_kts": 4.5,
  "notes": "Midday dock break between Race 6 and Race 7.",
  "races": [
    {
      "race_label": "Race 6",
      "course_name": "Course A",
      "start_time": "12:08:00",
      "finish_time": "12:51:30",
      "marks": ["13", "X2", "9"],
      "target_speed_kts": 4.5,
      "notes": "Clean right-end start"
    }
  ]
}
```

- All sidecar fields are optional; `start_time` / `finish_time` accept `HH:MM`, `HH:MM:SS` (interpreted in venue timezone on `race_date`), or full ISO-8601 timestamps.
- When `races` is provided in the sidecar, those explicit windows are used directly; otherwise races are auto-detected deterministically.

---

## 3. Deterministic Telemetry Analytics (`src/tools/telemetry.py`)

### 3.1 Parsing & Derived Channels
- Parses 0.5 s (or arbitrary Hz) rows into NumPy arrays; normalizes all timestamps to ISO-8601 with explicit local venue timezone offset.
- Computes:
  - Step distance (Haversine, nautical miles) and total track distance.
  - **Crab / Current + Leeway Drift Angle (`drift_deg`):** wrapped signed angular difference `(cog - hdg_true + 180) % 360 - 180` computed when `sog_kts >= 1.5` kt.
  - **Board / Heel sign:** port vs. starboard board splits inferred from sustained heel sign (`|heel| >= 2.0°`).

### 3.2 Break, Mark-Rounding, Course & Race Segmentation
- **Dock / Stationary Break Detection:** Identifies sustained stationary periods (`sog_kts < 0.3 kt` for ≥ 60 s) such as AYC Frostbite midday breaks, reporting them as `dock_breaks` and excluding them from active racing averages.
- **Course Mark Proximity:** Loads resolved course marks from `regattas/<slug>/course_area_resolved.json` (when present) and detects closest approaches (`<= 160 m`) to each mark (recording mark ID, name, closest distance in meters, timestamp, SOG, and heading).
- **Automatic Race Window Detection (when no sidecar `races` provided):**
  1. Splits the session by sustained dock/stationary breaks (`>= 10 min`).
  2. Within each active on-water session, identifies racing blocks anchored by course mark roundings (clusters of mark passages / distinct turning loops) and optional scheduled first-warning + Appendix U start timing (e.g., `first_warning + 3 min` when a start occurs near that time) or final return near the harbor finish/dock.
  3. Matches rounded marks against known SI course sequences when present (e.g., AYC Frostbite `Course A: 13 → X2 → 9`, `Course B: 13 → 5 → 9`) and labels races chronologically (`Race 1`, `Race 2`, or mapped to today's series race numbers when known).
  4. Falls back gracefully to a single active sailing session (`Session 1`) when no course marks are resolved, still computing full speed/heel/trim/drift/maneuver metrics and track map.

### 3.3 Per-Race, Leg-by-Leg, Start & Maneuver Metrics
- **Overall Session KPIs:** total recorded duration, active racing time, total racing distance (nm), dock/break duration, overall avg/p90/max SOG, total maneuvers, avg tack speed loss, peak observed drift angle.
- **Per-Race Summary:** race label, course name/marks sequence, start & finish local timestamps, elapsed duration, distance sailed (nm), rhumb-line sum (nm) & distance ratio, avg/p90/max SOG, `% time >= target_speed_kts` (when configured or defaulted), mean/p90 `|heel|`, port vs. starboard board `%` and avg SOG, mean pitch/trim, median/p90 `|drift_deg|`.
- **Start Execution Window (`-60 s` to `+60 s` around race start):** speed at start (`±5 s`), min/max speed in pre-start approach, `+30 s` acceleration (`sog_plus_30s - sog_at_start`), heading & drift across line, and heuristic start-anomaly detection (e.g., sharp reversal / speed drop `< 1.8 kt` near start indicating possible OCS dip-back or stalled start).
- **Leg-by-Leg Breakdown:** Splits each race at detected mark roundings (`Start → Mark 13`, `Mark 13 → X2`, etc.). For each leg: duration, sailed distance (nm), rhumb distance (nm), distance efficiency ratio, avg/p90/max SOG, `% >= target_speed`, mean/p90 `|heel|`, mean trim, median signed `drift_deg`, and maneuver count.
- **Maneuver & Mark-Rounding Log:** Detects sustained heading turns (`|ΔHDG| >= 50°` across a rolling window while moving `>= 2.0 kt`, with cooldown to avoid double-counting). Classifies as `Mark Rounding` (within `160 m` of a known mark or major turning point separating legs), `Tack` (heel sign flips across the turn), or `Gybe` / `Course Change`. Computes `entry_sog_kts`, `min_sog_kts`, `exit_sog_kts`, `speed_loss_kts`, `recovery_sec` (seconds to regain 90% of entry SOG, capped at 30 s), `turn_angle_deg`, and `heel_before → heel_after`.
- **Downsampled Chart Series:** Per-race 5-second (or ~120–200 point max) downsampled arrays (`elapsed_sec`, `local_time_label`, `sog_kts`, `hdg_true`, `cog`, `drift_deg`, `heel`, `trim`, `leg_label`) stored on `TelemetryRaceSummary` for crisp inline SVG rendering with interactive hover tooltips.

---

## 4. Static GPS Track Map Renderer (`src/render/track_map_renderer.py`)

- Pure-Python **Pillow + NumPy** renderer generating per-race PNG track maps under `regattas/<slug>/images/track_<boat_slug>_<date>_r<N>_<hash>.png` (referenced as `../images/...` on `TelemetryTrackMapRef`, resolved cleanly for nested boat folders).
- Reuses cached NOAA bathymetry DEM (`src/tools/bathymetry.py` + `course_area_resolved.json`) when available to draw the depth-banded shoreline basemap; falls back cleanly to a light nautical lat/lon grid when bathymetry cache/network is absent (fully offline-safe).
- Plots:
  - SOG-colored GPS track polyline with directional arrowheads at intervals.
  - Resolved course marks inside the race bounding box (labeled diamonds/circles).
  - Start marker (green), Finish marker (checkered/red), and Mark Rounding pins with timestamps.
  - Compact title banner, SOG color scale legend, and scale bar.

---

## 5. Pydantic Schema Contract (`src/models/briefing.py`)

- Stage 2 schema JSON (`RegattaBriefingSynthesis.model_json_schema()`) **MUST remain strictly under `20,000` bytes**.
- New deterministic models (attached to `RegattaBriefing.race_telemetry` after Stage 2):
  - `TelemetryTrackMapRef`
  - `TelemetryChartPoint`
  - `TelemetryManeuver`
  - `TelemetryLegSummary`
  - `TelemetryStartMetrics`
  - `TelemetryRaceSummary`
  - `TelemetryDockBreak`
  - `RaceTelemetryBriefing`
- Slim Stage 2 LLM draft on `RegattaBriefingSynthesis`:
  - `RaceTelemetryCommentaryDraft` (`headline_summary: str`, `execution_highlights: list[str]`, `coaching_observations: list[str]`)
  - `RegattaBriefingSynthesis.telemetry_commentary: RaceTelemetryCommentaryDraft | None = None`

---

## 6. Agent Tooling & Synthesis (`src/agent/briefing_agent.py`)

- New deterministic tool `get_race_telemetry` declared on `end_of_day` briefings when `boat_name` is configured, backed by `load_race_telemetry_for_briefing(...)` and a Stage 1 deterministic safety net.
- Returns a compact, token-efficient JSON summary (omitting raw 5-second chart arrays) to Gemini so Stage 2 can:
  1. Populate `telemetry_commentary` (`headline_summary`, `execution_highlights`, `coaching_observations`).
  2. Ground **Plan Execution Review** (`process_goal_checks`, `start_execution`, `beat_execution`, `run_execution`) and `executive_summary` in actual GPS/sensor evidence alongside crew feedback and official race results.
- After Stage 2, Python deterministically attaches the full `RaceTelemetryBriefing` (including chart series, maneuvers, legs, and rendered track map PNG refs) and merges `telemetry_commentary` into it.
- On non-`end_of_day` phases or when no matching telemetry exists, deterministically sets `briefing.race_telemetry = None`.

---

## 7. Rendering & Interactive Detail Page (`briefing_renderer.py`, `briefing.html.j2`, `telemetry.html.j2`)

### 7.1 Page 1 Summary (`end_of_day` Markdown & HTML)
- Rendered directly after **Plan Execution Review** and before **Competitor Feedback & On-Water Debrief**.
- Shows KPI strip, AI coaching synthesis (`headline_summary`, `execution_highlights`, `coaching_observations`), compact Race-by-Race table, and `Open Telemetry & Track Analysis →` launcher bar + top nav & `.page-tabs` links.
- Markdown renders full summary KPIs, race table, leg breakdowns, and maneuver summaries inline.

### 7.2 Dedicated Interactive Detail Page (`<stem>_telemetry.html`)
- Standalone HTML page with zero external dependencies (self-contained CSS + lightweight vanilla JS).
- Supports `?from=<stem>.html` dynamic back-navigation and sibling detail page tabs (`Tides & Currents`, `Written Race Plan`).
- Per race section includes:
  1. **Static GPS Track Map PNG** (SOG-colored track over bathymetry + marks + roundings).
  2. **Interactive SVG Charts with Synchronized Hover Tooltips:**
     - **SOG (kt)** chart (with optional target speed dashed line & mark-rounding vertical guides).
     - **Heel (°) & Trim (°)** dual-series chart.
     - **Drift / Crab Angle (`COG − HDG`, °)** chart.
     - Hovering or touching any chart moves a synchronized vertical crosshair across all three charts for that race and updates a live tooltip showing `Local Time`, `Leg`, `SOG`, `HDG`, `COG`, `Drift`, `Heel`, and `Trim`.
  3. **Start Execution Card** (`-60 s` to `+60 s` summary + anomaly alert badge if detected).
  4. **Leg-by-Leg Breakdown Table**.
  5. **Maneuver & Mark-Rounding Table** (color-coded speed loss & recovery time).

---

## 8. Acceptance Criteria

1. `RegattaBriefingSynthesis.model_json_schema()` stays strictly under `20,000` bytes.
2. `load_race_telemetry_for_briefing` discovers `Robinson Atlas 12-6-2026.csv` inside `telemetry/velvet_hammer/` by local date without renaming, excludes the 62-minute midday break from racing stats, detects both Dec 6 races with accurate mark roundings (`13`, `X2`/`5`, `9`), leg splits, maneuvers, and `-20°+` drift angles.
3. Optional JSON sidecar overrides (`start_time`, `finish_time`, `race_label`, `course_name`, `target_speed_kts`) work deterministically when present.
4. Strict per-boat privacy isolation: sibling boats and boat-agnostic briefings never read or export another boat's telemetry CSVs, JSON fields, HTML pages, or track PNGs.
5. `<stem>_telemetry.html` renders per-race GPS track PNGs, inline SVG charts with self-contained interactive hover tooltips, leg tables, start cards, and maneuver logs, and links cleanly from Page 1 and hubs.
6. The full offline pytest suite passes with zero regressions.
