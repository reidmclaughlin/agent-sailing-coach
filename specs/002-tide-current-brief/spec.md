# Feature Spec 002: NOAA Tide & Current Tool + Morning Race Brief Synthesizer (`002-tide-current-brief`)

## 1. Goal
Implement a deterministic NOAA CO-OPS tidal and current retrieval tool (`get_tidal_current_brief`) with local station metadata caching, wire it into the Gemini Morning Briefing Agent alongside existing weather (`get_weather_forecast`) and Sailing Instructions (`get_event_documents`, `get_course_diagrams`, `resolve_venue_coordinates`) tools, and synthesize a structured four-section **Tactical Tide & Current Brief** rendered across `.json`, `.md`, and standalone `.html` regatta briefings.

---

## 2. Data Inputs & External APIs

### 2.1 NOAA CO-OPS Metadata API (Station Discovery)
Base URL: `https://api.tidesandcurrents.noaa.gov/mdapi/prod/webapi/stations.json`

Three station catalogs are queried and cached locally:
1. `type=tidepredictions` — Harmonic tide prediction stations.
2. `type=currentpredictions` — Harmonic Reference (`"R"`) and Subordinate (`"S"`) current prediction stations.
3. `type=currents` — Live PORTS real-time acoustic Doppler current meters.

### 2.2 NOAA CO-OPS Data Getter API (Predictions & Nowcast)
Base URL: `https://api.tidesandcurrents.noaa.gov/api/prod/datagetter`

All requests use:
- `units=english` (tide height in feet MLLW, current speed in knots)
- `time_zone=lst_ldt` (venue local standard / daylight time)
- `format=json`
- `application=agent_sailing_coach`
- Strict HTTP timeout: `10.0` seconds via `httpx.Client` (no unbounded retries).

Queries executed per briefing run:
| Query | Product | Key Params | Condition |
| --- | --- | --- | --- |
| Tide Hi/Lo | `predictions` | `datum=MLLW`, `interval=hilo`, `begin_date=YYYYMMDD`, `end_date=YYYYMMDD` | Nearest tide station |
| Currents Max/Slack | `currents_predictions` | `interval=max_slack`, `begin_date=YYYYMMDD`, `end_date=YYYYMMDD` (+ `bin=<currbin>` when present) | Nearest 2 distinct current prediction stations |
| Currents Hourly Curve | `currents_predictions` | `interval=h`, `begin_date=YYYYMMDD`, `end_date=YYYYMMDD` (+ `bin=<currbin>` when present) | **ONLY** when station metadata `type == "R"` (Reference). **NEVER** queried for Subordinate (`"S"`) stations. |
| Live PORTS Nowcast | `currents` | `date=latest`, `bin=1` | **ONLY** when nearest live PORTS station is `<= 15.0 nm` AND `race_date` equals today's local date |

### 2.3 Local Station Metadata Caching
- **Cache Directory:** `.cache/noaa_stations/` (configurable via `cache_dir` argument for offline tests; added to `.gitignore`).
- **Cache Files:**
  - `.cache/noaa_stations/tidepredictions.json`
  - `.cache/noaa_stations/currentpredictions.json`
  - `.cache/noaa_stations/currents.json`
- **Cache Envelope:**
  ```json
  {
    "fetched_at": "2026-11-21T12:00:00-05:00",
    "station_type": "tidepredictions",
    "stations": [...]
  }
  ```
- **TTL Policy:** `30 days` (`2,592,000` seconds). If a valid cache file exists and is `<= 30 days` old (and `refresh_cache=False`), station metadata is read from disk with **0 Metadata API calls**.
- **Stale Fallback:** If the cache is expired and a network error or timeout occurs when refreshing, fall back to the stale local cache and emit an explicit warning rather than failing.

---

## 3. Tool & Schema Contracts

### 3.1 Python Tool Function (`src/tools/noaa_tides.py`)
```python
def get_tidal_current_brief(
    lat: float,
    lon: float,
    race_date: str | None = None,
    window_start: str = "09:00",
    window_end: str = "16:30",
    *,
    timezone_name: str = "America/New_York",
    cache_dir: Path | None = None,
    http_client: httpx.Client | None = None,
    refresh_cache: bool = False,
    as_of: datetime | None = None,
) -> dict[str, Any]:
```

#### Behavioral Requirements
1. **Coordinate & Date Validation:**
   - Validate signed decimal `lat` (`-90..90`) and `lon` (`-180..180`).
   - Normalize `race_date` accepting `YYYY-MM-DD`, `YYYYMMDD`, or `None` (defaulting to today in `timezone_name`). Emit canonical `YYYY-MM-DD` in the payload and `YYYYMMDD` in NOAA query params.
   - Parse `window_start` / `window_end` (`HH:MM`, default `09:00`–`16:30`) in `timezone_name`.
2. **Haversine Distance Ranking:**
   - Compute great-circle distance in nautical miles (`R = 3440.0695 nm`) from `(lat, lon)` to every station with valid numeric coordinates.
   - Select:
     - Nearest **1** tide station (`tidepredictions`).
     - Nearest **2 distinct** current prediction stations (`currentpredictions`), deduplicating multi-bin entries by `id` (preferring shallowest/surface `currbin` when multiple bins share the same station ID).
     - Nearest **1** live PORTS meter (`currents`) if and only if `distance_nm <= 15.0`.
3. **Current Station Proximity Weighting (`<= 0.25 nm`):**
   - Classify each selected current prediction station against a **`0.25 nm`** (quarter nautical mile) proximity threshold from `(lat, lon)`:
     - `is_local_to_course = (station.distance_nm <= 0.25)`
     - Set top-level `has_local_current_station` and `tactical_weighting`:
       - `"current_and_tide"` when at least one current prediction station is `<= 0.25 nm` from the course.
       - `"tide_primary_current_summary"` when no current prediction station is within `0.25 nm` (all current stations are distant regional references).
4. **Reference vs. Subordinate Branching:**
   - Inspect station metadata `type` (`"R"` vs `"S"`).
   - For `"R"` stations: fetch both `interval=max_slack` and `interval=h`; mark `hourly_curve_supported=True` and flag each hourly entry with `in_race_window: bool`, returning entries filtered/flagged for `[window_start, window_end]`.
   - For `"S"` stations: fetch `interval=max_slack` only; never call `interval=h`; set `hourly_curve_supported=False` and `hourly_curve=[]`.
4. **Timezone Normalization:**
   - Convert all NOAA `lst_ldt` timestamps (`YYYY-MM-DD HH:MM`) into ISO-8601 strings with explicit venue local timezone offsets via `zoneinfo.ZoneInfo(timezone_name)` (e.g., `2026-11-21T09:00:00-05:00`) alongside `local_time_label` (e.g., `09:00 EST`). Never pass naive timestamps to Gemini.
5. **Structured Return Payload:**
   - Serialized from Pydantic model `TidalCurrentBriefing` (`model_dump()`), containing:
     - `query_lat`, `query_lon`, `race_date`, `timezone`, `window_start`, `window_end`, `fetched_at`
     - `tide_station` (`NOAAStationInfo | None`, with `distance_nm`) and `tide_events` (`list[TideEvent]`)
     - `current_stations` (`list[CurrentStationPredictions]`, up to 2 nearest stations, each with `station`, `max_slack_events`, `hourly_curve_supported`, `hourly_curve`, `hourly_race_window`, `warnings`)
     - `live_nowcast` (`LiveCurrentObservation | None`)
     - `warnings` (`list[str]`)

### 3.2 Pydantic Models (`src/models/briefing.py`)
- `NOAAStationInfo`
- `TideEvent`
- `CurrentTurnEvent`
- `HourlyCurrentPoint`
- `CurrentStationPredictions`
- `LiveCurrentObservation`
- `TacticalTideCurrentAnalysis` with four explicit fields:
  1. `race_window_timeline`
  2. `starting_strategy_and_line_bias`
  3. `upwind_downwind_relief_strategy`
  4. `observed_vs_predicted_anomaly`
- `TidalCurrentBriefing`
- `RegattaBriefing.tidal_current_briefing: TidalCurrentBriefing | None = None`

### 3.3 Gemini Tool Declaration & Tactical Synthesizer (`src/agent/briefing_agent.py`)
- Declare `get_tidal_current_brief` in `_build_tool_declarations(...)` alongside `get_weather_forecast` (and future NWS marine weather providers), `get_event_documents` (NOR/SIs), `get_course_diagrams`, and `resolve_venue_coordinates`.
- **Phase Eligibility:** Expose `get_tidal_current_brief` whenever a target race date is known (always for `pre_day`; Day 1 for `pre_regatta` when Day 1 date is known; next race day for `end_of_day` when a subsequent race day exists). Harmonic tide/current predictions do not require a 48-hour horizon cap; live PORTS nowcast runs automatically only when `race_date` is today.
- **Stage 1 Prompt & Safety Net:** Instruct Gemini to call `get_tidal_current_brief` after `resolve_venue_coordinates` (passing the resolved decimal `lat`, `lon`, `race_date`, and SI-derived `window_start`/`window_end` when available). Include a deterministic safety net (mirroring `get_weather_forecast`) if Gemini exits Stage 1 without calling it while coordinates and race date are known.
- **Stage 2 Tactical Synthesizer Prompt:** When tidal/current data is returned, branch tactical synthesis on `tactical_weighting`:
  - **Local Current Mode (`has_local_current_station == True`, `<= 0.25 nm`):** Cross-reference the local current station vectors and tide predictions with forecast wind direction/speed and Sailing Instructions course/mark geometry across all four sections.
  - **Tide-Primary Mode (`has_local_current_station == False`, all current stations `> 0.25 nm`):** Weight tactics primarily to **tidal predictions (MLLW height, rising/falling stage, High/Low turn & slack windows, depth/shoaling)** and **only summarize** the distant current station(s) and their **potential regional impact** (citing exact station distance in nm and recommending an on-water pre-start drift check).
  Both modes populate `tidal_current_briefing.tactical_analysis` into the four required sections:
  1. **Race Window Timeline (`window_start`–`window_end`)**: Chronological summary of tide turns, slack-water windows, and peak flood/ebb velocities (knots & °T) during the race window (leading with tide turns in Tide-Primary Mode).
  2. **Starting Strategy & Line Bias**: Current set/drift (or tide stage + potential regional current impact + on-water drift check in Tide-Primary Mode) cross-referenced against forecast wind direction for pin vs. boat end bias, OCS/over-early risk, or sag-back risk.
  3. **Upwind & Downwind Relief / Conveyor Strategy**: Shallow shoreline relief against adverse current vs. main channel favorable boost on upwind and downwind legs (weighted to tidal height/depth/stage + potential regional current summary in Tide-Primary Mode), noting mid-race tide-turn timing shifts.
  4. **Observed vs. Predicted Anomaly Check**: Live PORTS meter readings (if available, flagging when regional `> 0.25 nm`) and recent wind/runoff context compared against harmonic tables to flag early, late, or stronger/weaker-than-predicted current.
- **Deterministic Telemetry Attachment:** After Stage 2 returns `RegattaBriefing`, deterministically attach the authoritative Python `TidalCurrentBriefing` stations, tide events, max/slack turns, hourly curve, and live nowcast onto `briefing.tidal_current_briefing`, preserving Gemini's `tactical_analysis` so NOAA numbers are never hallucinated or dropped.

### 3.4 Briefing Rendering (`src/render/briefing_renderer.py`, `briefing.html.j2`, `src/morning_briefing.py`)
- Render the **Tactical Tide & Current Brief** across `.json`, `.md`, and standalone `.html`:
  - The 4 structured tactical narrative cards/subsections.
  - Nearest station metadata badges (ID, name, Reference/Subordinate badge, distance in nm).
  - Tide High/Low table (highlighting events inside the race window).
  - Current Max/Slack table for both nearest current stations and Hourly Current Curve table for any Reference (`R`) station.
  - Live PORTS Nowcast callout card when available (or explicit note when not available/future date).

---

## 4. Edge Cases & Error Handling
- **NOAA JSON Error Payloads (`{"error": {"message": "..."}}`):** Capture into `warnings`, return empty list/`None` for that sub-query, and continue returning all other valid data (e.g., tide data still succeeds even if one current station fails).
- **Network Timeouts / HTTP 5xx:** Enforce `10s` timeout; degrade gracefully with warnings and stale-cache fallback for station metadata; never raise an unhandled exception into the Gemini tool loop.
- **Subordinate (`"S"`) Stations:** Strictly skip `interval=h` requests so NOAA does not return HTTP/JSON errors on subordinate stations.
- **Multi-Bin Current Prediction Stations:** Deduplicate by station ID so the 2 nearest current prediction stations are always 2 distinct geographic stations.
- **No Live PORTS Station Within 15 nm or Non-Today `race_date`:** Skip live `product=currents` query (0 extra HTTP calls) and set `live_nowcast=None`.
- **Invalid Coordinates or Unparseable Date/Window:** Return structured error payload with clear warnings rather than crashing.

---

## 5. Acceptance Criteria
- [ ] `src/tools/noaa_tides.py` implements `get_tidal_current_brief(lat, lon, race_date=None, window_start="09:00", window_end="16:30") -> dict` using NOAA CO-OPS Metadata & Data Getter APIs (`units=english`, `time_zone=lst_ldt`, `format=json`, 10s timeout).
- [ ] Station metadata (`tidepredictions`, `currentpredictions`, `currents`) is cached in `.cache/noaa_stations/` with a 30-day TTL and stale-cache network fallback; `.cache/` is ignored in `.gitignore`.
- [ ] Stations are ranked by Haversine distance in nautical miles; selects nearest 1 tide station, 2 distinct nearest current prediction stations, and nearest live PORTS station only if `<= 15 nm` and `race_date` is today.
- [ ] Hourly current curves (`interval=h`) are queried **only** for Reference (`"R"`) stations and **never** for Subordinate (`"S"`) stations, with race-window filtering/flagging.
- [ ] All returned timestamps are ISO-8601 with explicit local timezone offsets (never naive).
- [ ] NOAA `{"error": ...}` payloads, timeouts, and missing subordinate/live data degrade gracefully without crashing the agent loop.
- [ ] `get_tidal_current_brief` is declared and wired in `src/agent/briefing_agent.py` alongside weather and Sailing Instructions tools, with Stage 2 tactical synthesis producing all four required sections and deterministic attachment of NOAA telemetry.
- [ ] Markdown, HTML, and JSON briefing renderers display the Tactical Tide & Current Brief cleanly.
- [ ] Offline `pytest` suite (`tests/test_noaa_tides.py`) verifies Haversine ranking, 30-day cache hit/expiry/fallback, Reference vs. Subordinate branching, live PORTS 15 nm / today gating, NOAA error/timeout handling, and mocked Gemini agent + renderer end-to-end integration.
- [ ] A live smoke test against Annapolis / Severn River coordinates (`38.9784, -76.4922`) verifies real NOAA CO-OPS responses end-to-end, and all tests pass.
