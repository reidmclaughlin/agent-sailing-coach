# Walkthrough: Boat Configuration & Tuning Guide Integration (`004-boat-config-tuning-guide`)

## Summary of Changes

### 1. Feature Specification & Boat Configuration Layout
- Created [`specs/004-boat-config-tuning-guide/spec.md`](spec.md) defining the root-level `boats/` directory contract, schemas, wind-pattern matching thresholds, caching policy, and rendering layout.
- Added [`boats/_template/config.json`](../../boats/_template/config.json) (ignored automatically because `_template` starts with `_`) as a copyable configuration template.
- Added [`boats/velvet_hammer/config.json`](../../boats/velvet_hammer/config.json) configured for `Velvet Hammer` (`J/105`) linked to `working/DOYLEJ105TuningGuide.pdf` with `sail_selection_mode: "auto_by_wind"` and full sail/batten inventory.
- Updated [`regattas.csv`](../../regattas.csv) to populate `boat_name` with `Velvet Hammer`.

### 2. Pydantic Data Models
- Created [`src/models/boat.py`](../../src/models/boat.py) defining:
  - `BoatConfig` & `TuningGuideConfig` (separating static physical `hull_variant` / `hull_construction` from dynamic wind-driven `sail_selection_mode` and `sail_inventory`).
  - `TuningGuideProfile`, `BaseRigSetup`, `RigSettingEntry`, `SailSelectionRule`, `WindConditionSetup`, and `ConditionPatternRule` (using typed lists for reliable Gemini Structured Outputs).
  - `DetectedWindPattern`, `ForecastWindAnalysis`, and `MatchedPatternGuidance`.
- Updated [`src/models/briefing.py`](../../src/models/briefing.py) to add `BoatSetupBriefing` and slim Stage 2 `BoatSetupCommentaryDraft`, wired onto `RegattaBriefing.boat_setup_briefing` and `RegattaBriefingSynthesis.boat_setup_commentary`.

### 3. Boat Config Loader & Two-Stage Tuning Guide Engine
- Created [`src/tools/boats.py`](../../src/tools/boats.py):
  - `discover_boat_configs()` scans `boats/*/config.json` while ignoring `_`-prefixed and `.`-prefixed directories.
  - `resolve_boat_config()` links strictly when `boat_name` is defined in `regattas.csv` (or CLI `--boat-name`), matching normalized `(boat_name, boat_class)`, disambiguating same-name boats across classes, and degrading gracefully with a warning if unconfigured.
  - `resolve_tuning_guide_pdf_path()` resolves relative to boat folder, project root, or absolute path.
- Created [`src/tools/tuning.py`](../../src/tools/tuning.py):
  - **Stage A (`convert_tuning_guide_pdf_to_markdown`)**: Deterministic `pymupdf4llm` PDF → Markdown conversion cached by PDF SHA-256 hash in `boats/_cache/tuning_guides/<stem>_<sha12>.md`.
  - **Stage B (`extract_tuning_guide_profile`)**: One-time Gemini Structured Outputs extraction into `boats/_cache/tuning_guides/<stem>_<sha12>.json` (reused with 0 LLM calls on subsequent runs), preserving separate hull variants (e.g., `New Scrim Boats` vs `Old Pre-Scrim Boats`), multi-sail-suite tables (e.g., `AP Sails` vs `Heavy Air Sails`), wind-strength sail/batten rules, and dynamic wind/sea-state pattern rules.
  - **Stage C (`analyze_forecast_wind_patterns`)**: Deterministically analyzes race-window weather timelines to detect `building_breeze`, `dying_breeze`, `steady_breeze`, `gusty_puffy`, and `shifty_oscillating` (oscillating, veering, or backing) patterns with quantified forecast evidence.
  - **Stage D (`match_tuning_guide_to_forecast`)**: Filters static hull variants, dynamically chooses sails/suites/battens from forecast wind strength (detecting crossover windows when forecast spans both suites), selects `primary_band` + `transition_bands`, matches tuning guide `condition_patterns` and speed thresholds, and falls back to **Base Rig Setup & Quick-Tune Reference** when no forecast is available yet (`> 48h` out).

### 4. Standalone Boat Management CLI
- Created [`src/manage_boats.py`](../../src/manage_boats.py) with `list`, `init`, `ingest`, and `preview` subcommands.

### 5. Briefing Agent, CLI, Renderers & Docs
- Updated [`src/agent/briefing_agent.py`](../../src/agent/briefing_agent.py) to declare `get_boat_tuning_setup` on `pre_day` and `pre_regatta` when `boat_name` is configured, include a post-weather safety net, synthesize `boat_setup_commentary` in Stage 2, deterministically merge guide numbers/patterns, and force `boat_setup_briefing = None` when `boat_name` is blank or on `end_of_day`.
- Updated [`src/morning_briefing.py`](../../src/morning_briefing.py) with `--boats-dir` and a `"Boat Setup"` summary row.
- Updated [`src/render/briefing_renderer.py`](../../src/render/briefing_renderer.py), [`src/render/templates/briefing.html.j2`](../../src/render/templates/briefing.html.j2), and added [`src/render/templates/quick_tune_reference.html.j2`](../../src/render/templates/quick_tune_reference.html.j2) to render the **Boat Setup & Tuning** section (and `.stat-card`) directly after Weather & Tidal Current briefs, and extract **Quick-Tune Reference Settings (All Wind Bands)** + **Base Rig Setup** onto a dedicated shared `quick_tune_reference.html` page fingerprinted with SHA-256 so it is reused untouched across race days unless the boat config or tuning guide changes.
- Updated [`HOW_TO_RUN.md`](../../HOW_TO_RUN.md) with boat configuration and `manage_boats.py` instructions.

---

## Verification Results

### Automated Tests (`pytest`)
- Added [`tests/test_boat_tuning.py`](../../tests/test_boat_tuning.py) (7 tests covering workspace config & `regattas.csv`, strict `boat_name` linking & class disambiguation, real J/105 PDF → Markdown conversion & SHA-256 JSON caching, deterministic wind pattern detection & Doyle matching, dynamic wind-driven `AP Sails` vs `Heavy Air Sails` selection including crossover on North Sails profile, agent/renderer lifecycle across `pre_day`/`pre_regatta`/`end_of_day`/blank `boat_name`, and `manage_boats.py` CLI).
- Ran `.venv/bin/pytest -v -k "not live"` → **52 passed, 0 failed**.

### Live PDF Ingestion & End-to-End Smoke Tests
1. **Doyle J/105 PDF Live Ingestion** (`manage_boats.py ingest --boat-name "Velvet Hammer"`):
   - Extracted `Doyle Sailmakers J/105 Tuning Guide`, `Loos #10 Rod Tension Gauge`, **6 wind bands** across `New Scrim Boats` and `Old Pre-Scrim Boats` (`Light 2-10`, `Medium 10-20`, `Heavy 20+`), **2 sail/batten selection rules**, and **8 condition patterns**.
2. **North Sails J/105 PDF Live Ingestion** (`manage_boats.py ingest --pdf working/J105_TuningGuide_13xx_north.pdf --boat-class "J/105" --sailmaker "North Sails"`):
   - Extracted `North Sails J/105 Tuning Guide`, `Loos RT-10M Rod Tension Gauge`, **8 wind bands** across `AP Sails` (5 bands) and `Heavy Air Sails` (3 bands), **2 sail selection rules**, and **8 condition patterns**.
3. **Offline Wind-Pattern Match Preview** (`manage_boats.py preview --boat-name "Velvet Hammer" --boat-class "J/105" --wind-start 8 --wind-end 15 --gust 20 --dir-start 310 --dir-end 330`):
   - Matched `Building Breeze (+5.2 kt)`, `Gusty / Puffy Conditions`, `Heavy Top Batten Switch Threshold (>10 kt)`, `Spinnaker Tack Height Schedule`, and Chop vs. Flat Water sea-state advisories against the cached Doyle profile.
4. **Live `pre_day` Briefing Smoke Test** (`src/morning_briefing.py --input regattas.csv --phase pre_day --day 3`):
   - Automatically linked `Velvet Hammer` (`J/105`) from `regattas.csv`, hit the cached Doyle profile in `0.0s`, rendered Base Reference Mode (since Day 3 `2026-11-29` is > 48h out), and produced [`day_03_2026-11-29_pre_day.md`](../../regattas/50577_20262027_AYC_Frostbite_Series_1/briefings/day_03_2026-11-29_pre_day.md) and [`day_03_2026-11-29_pre_day.html`](../../regattas/50577_20262027_AYC_Frostbite_Series_1/briefings/day_03_2026-11-29_pre_day.html).
