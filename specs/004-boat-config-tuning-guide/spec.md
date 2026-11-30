# Feature Spec 004: Boat Configuration & Tuning Guide Integration (`004-boat-config-tuning-guide`)

## 1. Goal
Introduce a reusable, root-level **Boat Configuration** system (`boats/<boat_slug>/config.json`) keyed by `boat_name` and `boat_class` as defined in `regattas.csv`. The first boat configuration capability links a boat to its **Tuning Guide PDF**, converts that PDF into a reusable two-layer cached format (clean Markdown + structured `TuningGuideProfile` JSON), and deterministically matches forecast wind conditions and wind patterns against patterns described in the tuning guide to generate actionable **Boat Setup & Tuning** suggestions in pre-race briefings.

Key domain & operational principles:
- **Strict `regattas.csv` Boat Linking:** A boat configuration is only linked and applied when `boat_name` is defined in `regattas.csv` (or overridden via `--boat-name`). When `boat_name` is blank, no boat configuration is linked and no warning is emitted.
- **Static Hull Construction vs. Dynamic Wind-Driven Sail Selection:** A boat has a fixed physical hull/rig variant (e.g., `New Scrim Boats` vs. `Old Pre-Scrim Boats`), whereas boats carry **multiple sails / sail suites** (e.g., AP Sails and Heavy Air Sails, or light/heavy top battens). Which sails/battens to hoist is decided dynamically by the forecast wind strength and tuning guide guidance (`sail_selection_mode = "auto_by_wind"`), never hardcoded away in the boat config.
- **Pre-Race Briefing Integration:** Forecast-matched boat setup appears in `pre_day` briefings (and `pre_regatta` briefings when Day 1 weather is within the 48-hour forecast window). When no wind forecast is available yet (e.g., `> 48h` out), the briefing falls back cleanly to **Base Rig Setup & Quick-Tune Reference** with an explicit availability note. `end_of_day` briefings omit boat setup.

---

## 2. Boat Configuration Directory & File Contract (`boats/`)

### 2.1 Directory Layout
```
boats/
├── _template/
│   └── config.json               # Copyable template (ignored automatically; starts with '_')
├── _cache/
│   └── tuning_guides/
│       ├── <stem>_<sha12>.md     # Cached pymupdf4llm Markdown with YAML frontmatter
│       └── <stem>_<sha12>.json   # Cached TuningGuideProfile structured JSON
└── <boat_slug>/
    └── config.json               # Per-boat configuration (e.g., boats/velvet_hammer/config.json)
```

### 2.2 Discovery & Ignored Paths
- Scans `boats/*/config.json` (non-recursive).
- Ignores directories whose names start with `.` or `_` (such as `_template`, `_cache`).
- Normalizes `boat_name` and `boat_class` with lowercase alphanumeric folding (`"J/105"` ↔ `"j105"`, `"Velvet Hammer"` ↔ `"velvethammer"`).
- Matches on normalized `boat_name` AND (when `boat_class` is set in `regattas.csv`) normalized `boat_class`. If multiple boats share a name across different classes, `boat_class` disambiguates them.
- If `boat_name` is set in `regattas.csv` / CLI but no matching `boats/*/config.json` exists, degrades gracefully with an explicit warning in `data_warnings`.

### 2.3 Extensible `BoatConfig` Schema (`src/models/boat.py`)
```json
{
  "boat_name": "Velvet Hammer",
  "boat_class": "J/105",
  "sail_number": "",
  "hull_construction": "",
  "tuning_guide": {
    "pdf_path": "working/DOYLEJ105TuningGuide.pdf",
    "sailmaker": "Doyle Sailmakers",
    "hull_variant": "",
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
- `tuning_guide.pdf_path` resolves relative to the boat folder first (`boats/<slug>/`), then relative to project root, then as an absolute path.

---

## 3. Two-Stage Cached Tuning Guide Conversion (`src/tools/tuning.py`)

### 3.1 Stage A — Deterministic PDF → Markdown (`convert_tuning_guide_pdf_to_markdown`)
- Computes SHA-256 of the source PDF bytes.
- Cache path: `boats/_cache/tuning_guides/<sanitized_stem>_<sha256[:12]>.md`.
- Converts using `pymupdf4llm.to_markdown(str(pdf_path))` and writes YAML frontmatter (`source_pdf`, `pdf_sha256`, `page_count`, `converted_at`).
- Emits an explicit warning if extracted text is `< 20` characters (scanned image-only PDF).

### 3.2 Stage B — One-Time Structured Extraction (`extract_tuning_guide_profile`)
- Cache path: `boats/_cache/tuning_guides/<sanitized_stem>_<sha256[:12]>.json`.
- Reuses cached JSON whenever `pdf_sha256` and `schema_version` match (0 LLM calls) unless `refresh=True`.
- On cache miss, invokes `google-genai` Structured Outputs (`temperature=0.0`, `response_schema=TuningGuideProfile`) using typed Pydantic lists (`RigSettingEntry`, `WindConditionSetup`, `SailSelectionRule`, `ConditionPatternRule`) with no free-form dict fields so constrained decoding is deterministic and reliable.
- Captures:
  - **`base_rig_setup`**: mast butt, J measurement, forestay length, mast rake, pre-bend, base shroud settings, prep notes.
  - **`available_hull_variants`** & **`available_sail_suites`**: separates physical hull/rig variants (e.g., `New Scrim Boats` vs. `Old Pre-Scrim Boats`) from sail suites carried aboard (e.g., `AP Sails` vs. `Heavy Air Sails`).
  - **`sail_selection_rules`**: explicit wind-strength rules for choosing sails/suites/battens (e.g., heavy top batten `> 10 kt`, AP vs. Heavy Air sail suite crossover, jib/spinnaker choices).
  - **`wind_profiles`**: ordered `WindConditionSetup` bands with `wind_min_kts`, `wind_max_kts`, `hull_variant`, `sail_suite`, `rig_settings`, `mainsail_setup`, `jib_setup`, `downwind_setup`, `crew_weight_placement`, `source_section`.
  - **`condition_patterns`**: `ConditionPatternRule` entries categorized by `pattern_type` (`building_breeze`, `dying_breeze`, `gusty_puffy`, `steady_breeze`, `shifty_oscillating`, `chop_or_waves`, `flat_water`, `speed_threshold`, `other`).
- Stamps deterministic `source_pdf`, `pdf_sha256`, and ISO-8601 local timezone `extracted_at` before saving atomically.

---

## 4. Deterministic Wind Pattern Analysis & Matching (`src/tools/tuning.py`)

### 4.1 Forecast Wind Pattern Detection (`analyze_forecast_wind_patterns`)
Operates deterministically on `WeatherBriefing.timeline`:
- Computes `sustained_min_kts`, `sustained_max_kts`, `sustained_avg_kts`, `first_warning_wind_kts` (nearest timeline step to `first_warning_time`, defaulting to first step), `gust_max_kts`, and `max_gust_spread_kts`.
- **Speed Trend:** compares first-third mean vs. last-third mean sustained wind:
  - `delta >= +3.0 kt` → `building_breeze` (`wind_trend = "building"`)
  - `delta <= -3.0 kt` → `dying_breeze` (`wind_trend = "dying"`)
  - otherwise → `steady_breeze` (`wind_trend = "steady"`)
- **Gustiness:** `max_gust_spread_kts >= 4.0 kt` OR `(gust_max_kts / sustained_avg_kts) >= 1.25` → `gusty_puffy`.
- **Direction Pattern:** computes unwrapped circular step-to-step heading deltas; total span `>= 20°` with direction reversals → `shifty_oscillating`; monotonic shift `>= 15°` records persistent right (veering) or left (backing) shift.

### 4.2 Deterministic Tuning Guide Matcher (`match_tuning_guide_to_forecast`)
1. **Static Hull Variant Filter:** filters `wind_profiles` and `condition_patterns` by `config.tuning_guide.hull_variant` (or `config.hull_construction`), always keeping `"All"` entries. If unset and multiple hull variants exist, keeps all and adds a clarifying note.
2. **Dynamic Sail Selection by Wind Strength (`sail_selection_mode == "auto_by_wind"`):**
   - Evaluates `profile.sail_selection_rules` whose `[wind_min_kts, wind_max_kts]` range overlaps the forecast wind envelope `[sustained_min_kts, max(sustained_max_kts, gust_max_kts)]`, producing `recommended_sails`.
   - When the profile defines multiple `sail_suite` groups (e.g., `AP Sails` vs. `Heavy Air Sails`), selects the suite(s) recommended for the forecast wind strength (or marks a crossover when forecast spans both ranges).
3. **Wind Band Matching (when forecast is available):**
   - **`primary_band`**: matches `first_warning_wind_kts` (or `sustained_avg_kts`) to `[wind_min_kts, wind_max_kts]` (with nearest-band fallback below lowest min).
   - **`transition_bands`**: any additional bands crossed by `[sustained_min_kts, sustained_max_kts]` or gust peaks across the race window.
4. **Wind Pattern Rule Matching:**
   - Matches every `DetectedWindPattern.pattern_type` against `profile.condition_patterns` (checking optional `[wind_min_kts, wind_max_kts]` overlap), PLUS matches all `speed_threshold` rules whose range intersects the forecast wind envelope.
5. **No-Forecast Fallback (`weather_briefing` is None or empty):**
   - Sets `forecast_matched = False`, populates `base_rig_setup` and hull-filtered `reference_bands` (Quick-Tune table) + `sail_selection_rules`, and sets an explicit `availability_note`.

---

## 5. Gemini Agent, CLI & Renderer Integration

### 5.1 Agent (`src/agent/briefing_agent.py`)
- Accepts `boats_dir: Path = Path("boats")`.
- Resolves boat config ONLY when `regatta.boat_name` is set and `request.phase in ("pre_day", "pre_regatta")`.
- Exposes `get_boat_tuning_setup` tool in Stage 1; directs Gemini to call it after `get_weather_forecast`.
- Includes deterministic post-Stage-1 safety net: runs (or re-runs) `get_boat_tuning_setup` if never called OR if weather arrived after the first call.
- Stage 2 synthesizes slim `BoatSetupCommentaryDraft` (`setup_headline`, `dock_out_rig_plan`, `on_water_transition_plan`, `sail_and_crew_setup`), merged deterministically onto `BoatSetupBriefing` after Stage 2.
- Enforces `briefing.boat_setup_briefing = None` on `end_of_day` or when `boat_name` is blank.

### 5.2 Standalone Boat CLI (`src/manage_boats.py`)
- `list`: list configured boats, classes, tuning guides, and cache status.
- `init`: create a new `boats/<boat_slug>/config.json` (with optional `--ingest`).
- `ingest`: convert and extract PDF(s) to cached Markdown + `TuningGuideProfile` JSON.
- `preview`: dry-run wind pattern matching for a boat against sample wind min/max/gust/shift inputs.

### 5.3 Rendering (`src/render/briefing_renderer.py`, `briefing.html.j2`, `src/morning_briefing.py`)
- Adds `--boats-dir` CLI flag and `"Boat Setup"` CLI summary row.
- Renders **Boat Setup & Tuning** directly after Weather & Tidal Current sections in `pre_day` and `pre_regatta` Markdown and HTML, plus a `.stat-card` in `.stats-grid`.

---

## 6. Acceptance Criteria
- [ ] `boats/_template/config.json` and `boats/velvet_hammer/config.json` (aligned with `working/DOYLEJ105TuningGuide.pdf`) exist, and `regattas.csv` defines `Velvet Hammer` as `boat_name`.
- [ ] Blank `boat_name` links no boat configuration; defined `boat_name` links by normalized `(boat_name, boat_class)` with graceful warning if unconfigured.
- [ ] Both `working/DOYLEJ105TuningGuide.pdf` and `working/J105_TuningGuide_13xx_north.pdf` convert cleanly to cached Markdown + `TuningGuideProfile` JSON.
- [ ] Sail selection is decided dynamically by forecast wind strength (boats carry both sails), while static hull construction filters hull-specific rig settings.
- [ ] Deterministic wind pattern detection (`building_breeze`, `dying_breeze`, `gusty_puffy`, `steady_breeze`, `shifty_oscillating`) matches tuning guide pattern rules and speed thresholds accurately.
- [ ] Pre-race briefings (`pre_day` and `pre_regatta`) render forecast-matched Boat Setup & Tuning (or Base Rig Setup & Quick-Tune Reference when no forecast is available) in JSON, Markdown, HTML, and CLI summary; `end_of_day` omits it.
- [ ] Full `pytest` suite (`tests/test_boat_tuning.py` + all existing tests) passes.
- [ ] Live ingestion verification against both J/105 PDFs in `working/` and live `manage_boats.py preview` / briefing smoke test succeed.
