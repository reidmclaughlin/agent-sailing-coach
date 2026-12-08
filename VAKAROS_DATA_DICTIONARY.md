# Vakaros Atlas CSV Export — Data Dictionary

Reference documentation for the Vakaros Atlas GPS/IMU telemetry CSV format ingested by `agent-sailing-coach` (Spec `010-vakaros-race-telemetry`, implemented in `src/tools/telemetry.py`).

Verified against `working/Robinson Atlas 12-6-2026.csv` (Velvet Hammer, J/105 USA 303, 2026/2027 AYC Frostbite Series 1 — Day 4, December 6, 2026).

---

## 1. File-Level Specification

| Property | Value |
| --- | --- |
| **Source System** | Vakaros Atlas (standalone GNSS + 9-axis IMU export) |
| **Format** | RFC 4180 CSV, UTF-8 encoding, `CRLF` (`\r\n`) line endings, 1 header row |
| **Sampling Rate** | **2.0 Hz** (`0.5 s` uniform interval; initial sample offset `0.1 s`, zero gaps > 2 s in reference file) |
| **Reference File Size** | `31,909` data rows (`31,910` lines), `3.05 MB` (`3,053,287` bytes) |
| **Completeness** | `0` nulls / `0` NaNs across all 8 columns |
| **Reference Window** | `2026-12-06T16:17:59.900+0000` to `2026-12-06T20:43:53.500+0000` (`11:17:59`–`15:43:53 EST`, `4h 25m 53.6s`) |
| **Storage Path** | `regattas/<regatta_slug>/telemetry/<boat_slug>/<filename>.csv` (auto-matched by local race date; no renaming required) |

---

## 2. Column-by-Column Data Dictionary

| # | Column Name | Data Type & Format | Units | Valid Range / Observed (Dec 6) | Definition, Sign Convention & Data Quirks |
| --- | --- | --- | --- | --- | --- |
| 1 | `timestamp` | String (ISO-8601 UTC)<br>`YYYY-MM-DDTHH:MM:SS.mmm+0000` | UTC timestamp (ms precision) | `2026-12-06T16:17:59.900+0000` – `2026-12-06T20:43:53.500+0000` | GNSS-synchronized UTC timestamp for each sample. Uses `+0000` offset without a colon; normalize to the regatta's IANA venue timezone (e.g., `America/New_York`) before display or race-date matching. |
| 2 | `latitude` | Float (15 decimal places, WGS84) | Degrees North (`+N` / `-S`) | `38.9682°` – `38.9830°` | Signed decimal GNSS latitude. Numeric precision is `1e-15°` (real-world dual-frequency GNSS positioning accuracy is typically ~0.5–1.5 m). |
| 3 | `longitude` | Float (15 decimal places, WGS84) | Degrees East (`+E` / `-W`) | `-76.4850°` – `-76.4611°` | Signed decimal GNSS longitude (negative in Western Hemisphere). |
| 4 | `sog_kts` | Float (`3` decimal places, `0.1 kt` steps) | Knots (`kt`) | `0.000` – `8.300` (p50 `3.000`, p95 `5.700`) | **Speed Over Ground** measured by GNSS. Drops cleanly to `0.000` when moored/docked. Includes tidal current velocity (not through-water boat speed `BSP`). |
| 5 | `cog` | Float (`1` decimal place) | Degrees True (`°T`) | `0.0` – `360.0` (inclusive) | **Course Over Ground** — actual direction of travel over the earth (`0°`/`360°` = N, `90°` = E, `180°` = S, `270°` = W).<br>**Quirk 1:** Both `0.0` and `360.0` appear; always normalize modulo `360`.<br>**Quirk 2:** Freezes at its last valid value when stationary (`sog_kts = 0.000`) and becomes noisy below `~1.5 kt`. |
| 6 | `hdg_true` | Float (`1` decimal place) | Degrees True (`°T`) | `0.0` – `360.0` (inclusive) | **True Heading** — direction the bow is pointing from the Atlas internal magnetic compass corrected for magnetic variation.<br>**Quirk:** Both `0.0` and `360.0` appear; remains live and responsive even when stationary (`sog_kts = 0.000`). |
| 7 | `heel` | Float (`1` decimal place) | Degrees (`°`) | `-25.1°` to `+15.8°` (p5 `-9.2°`, p50 `-1.4°`, p95 `+4.7°`) | **Roll / Heel Angle** from the Atlas IMU.<br>**Sign convention (verified against Dec 6 easterly wind):**<br>• **Negative (`-`)** = heeling to **port** (wind on starboard → **starboard tack**)<br>• **Positive (`+`)** = heeling to **starboard** (wind on port → **port tack**)<br>A small static reading at the dock (e.g., `-1.5°`) reflects mounting zero or dock list. |
| 8 | `trim` | Float (`1` decimal place) | Degrees (`°`) | `-6.0°` to `+7.8°` (p5 `-0.6°`, p50 `+0.2°`, p95 `+1.0°`) | **Fore-and-Aft Pitch / Trim Angle** from the Atlas IMU.<br>**Sign convention:**<br>• **Positive (`+`)** = bow up<br>• **Negative (`-`)** = bow down |

---

## 3. Sample Records

```csv
timestamp,latitude,longitude,sog_kts,cog,hdg_true,heel,trim
```

- **Active Racing (Race 6 channel reach, starboard tack heeling `10.2°` to port, `-6.0°` drift):**
  ```csv
  2026-12-06T17:32:34.500+0000,38.971222900000001,-76.462403999999992,6.300,343.3,349.3,-10.2,0.3
  ```
- **Stationary at Dock (midday break — `sog_kts` = `0.000`, `cog` frozen at `190.4°`):**
  ```csv
  2026-12-06T18:22:59.500+0000,38.975524399999998,-76.478658099999990,0.000,190.4,230.8,-1.7,-0.2
  ```

---

## 4. Derived Metrics Computed by `src/tools/telemetry.py`

Because the standalone Atlas export contains high-frequency GNSS + IMU data without wind channels, the post-race pipeline derives the following sailing metrics deterministically:

| Derived Metric | Formula / Method | Interpretation |
| --- | --- | --- |
| **Drift / Crab Angle (`drift_deg`)** | Wrapped `(cog - hdg_true + 180) % 360 - 180` when `sog_kts >= 1.5 kt` | Combined **tidal current set + hull leeway** in degrees. Negative = track pulled counter-clockwise (left) of bow; positive = pulled clockwise (right) of bow. |
| **Step & Cumulative Distance (`nm`)** | Great-circle Haversine distance between consecutive `(latitude, longitude)` samples (filtering GPS spikes `> 40 m/s`) | Actual distance sailed over ground per leg, per race, and across the full recording. |
| **Distance Efficiency Ratio** | `distance_sailed_nm / rhumb_distance_nm` | Measures extra distance sailed vs. straight-line mark-to-mark distance (`~1.00x` on reaches/runs; `~1.4–1.7x` on upwind beats). |
| **Stationary / Dock Breaks** | Contiguous periods where `sog_kts < 0.35 kt` for `>= 60 s` (breaks `>= 10 min` split on-water sessions) | Separates midday dock breaks (e.g., AYC Frostbite) from active racing so averages are never diluted by dock time. |
| **Board / Heel Splits** | Samples with `heel <= -2.0°` vs. `heel >= +2.0°` | Percentage of time and average SOG on each tack/board. |
| **Mark Roundings & Courses** | Closest approach (`<= 160 m` fixed marks, `<= 350 m` approximate dropmarks snapped to sharpest turn) matched against `course_area_resolved.json` and SI Attachment B course sequences | Identifies the exact course sailed (e.g., Course A / Course B) and splits races into mark-to-mark legs. |
| **Maneuvers (Tacks, Gybes, Roundings)** | Rolling `|Δhdg_true| >= 50°` while `sog_kts >= 1.8 kt`, classified using mark proximity, `heel` sign reversal, turn magnitude, and speed drop | Reports `entry_sog_kts`, `min_sog_kts`, `exit_sog_kts`, `speed_loss_kts`, and `recovery_sec` (time to regain `90%` of entry SOG, up to `30 s`). |
| **Start Window (`-60s` to `+60s`)** | Speed at start (`±5 s`), `+30 s` acceleration, pre-start speed range, line heading/drift, and OCS dip-back anomaly detection | Quantifies acceleration off the line and flags stalled starts or sharp reversal signatures. |

---

## 5. Channels Not Present in Standalone Atlas Exports

The following sailing channels are **not** included in this 8-column export (they only appear when external NMEA 2000 / wireless sensors or Atlas start-line logs are paired and exported):

- **Wind:** `TWS`, `TWD`, `AWS`, `AWA` (true and apparent wind speed/direction)
- **Hydrodynamics:** `BSP` / `STW` (through-water boat speed from paddlewheel/ultrasonic log), water depth, sea temperature
- **Performance / Line:** VMG to wind, polar `%`, distance-to-line (`DTL`), time-to-burn (`TTB`)

---

## 6. Optional JSON Sidecar Overrides

To override automatic race segmentation (for postponements, general recalls, or custom drop marks) or set a light-air target speed benchmark, place a JSON file alongside the CSV using the same filename stem (`<csv_stem>.meta.json` or `<csv_stem>.json`):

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
      "finish_time": "12:51:38",
      "marks": ["13", "X2", "9"],
      "target_speed_kts": 4.5,
      "notes": "Clean right-end start"
    }
  ]
}
```

- All fields are optional; `start_time` and `finish_time` accept local `HH:MM`, `HH:MM:SS`, or full ISO-8601 timestamps.
