# Feature Spec 007: Strategic Briefing Insights & Race-by-Race Impact Analysis (`007-strategic-briefing-insights`)

## 1. Goal

Enrich both end-of-day recaps and pre-race briefings with coach-grade, data-grounded strategic commentary backed by deterministic Python standings analytics:

1. **End-of-Day Recap (`end_of_day`) — Standings & Race Results Recap:**
   - Discuss **how each race sailed on that race day** impacted overall division standings (race winners/podium, lead/podium changes, biggest rank climbers/sliders, point-spread shifts, and throwout activation/changes).
   - For **boat-specific briefings** (`boat_name_focus` set), include both per-race target-boat impact (`target_boat_impact`) and a concise day-level synthesis (`target_boat_day_impact`) explaining how that day's races shifted the target boat's position, net score, throwout status, and gaps to the boats immediately ahead and behind.
   - Deterministically identify which races were sailed on Day $N$ using Day 1 (`prior_races_completed = 0`) or the prior day's saved briefing JSON (`races_completed`), falling back to all completed races when no prior briefing exists.
2. **Pre-Race Brief (`pre_day`) — Strategic Considerations:**
   - Add a dedicated **Strategic Considerations** section written from a sailing coach's perspective:
     - **Coach's Game Plan Overview** (`coach_overview`): 2–3 sentence overarching tactical mindset for the day.
     - **Weather & Tactical Strategy** (`weather_strategy`): 3–5 concrete coach recommendations grounded in the day's weather forecast (wind range, building/dying trend, persistent/oscillating shifts, puffs/gusts, chop, visibility/alerts) cross-referenced with NOAA tides/currents, course geometry, and prior-day venue notes.
     - **Boats to Watch on the Water** (`boats_to_watch`): 2–5 prioritized competitor boats with grounded standings/gap/trend/throwout context (Day 2+ from `get_race_results`) or scratch-sheet entry context (Day 1 from `get_fleet_entries`, without fabricating scores) and actionable on-water tactical guidance.
   - Active on `pre_day` only (`strategic_considerations = None` on `end_of_day` and `pre_regatta`).

---

## 2. Pydantic Schema Contract (`src/models/briefing.py`)

All new fields have safe defaults so previously generated `.json` briefings remain 100% valid.

- `RaceImpactNote(BaseModel)`:
  - `race_label: str` — Race identifier (e.g., `"Race 4"`).
  - `overall_impact: str` — Concise 1–3 sentence discussion of how the race impacted overall division standings.
  - `target_boat_impact: str | None = None` — Boat-specific impact for that race (populated only when `boat_name_focus` is set).
- `DivisionStandingSummary` extensions:
  - `race_by_race_impact: list[RaceImpactNote] = Field(default_factory=list)`
  - `target_boat_day_impact: str | None = None`
- `BoatToWatch(BaseModel)`:
  - `boat_name: str` — Competitor boat name (with sail number/skipper when available).
  - `standing_or_context: str = ""` — Current standing, net points, exact gap, recent trend, or Day 1 entry context.
  - `watch_category: str = ""` — Short tactical role badge (e.g., `"Fleet Leader / Benchmark"`, `"Direct Rival Ahead"`, `"Threat Behind"`, `"In-Form Mover"`, `"Key Class Entry"`).
  - `tactical_guidance: str` — Concrete on-water coaching advice for racing against or reading this boat.
- `StrategicConsiderations(BaseModel)`:
  - `coach_overview: str = ""`
  - `weather_strategy: list[str] = Field(default_factory=list)`
  - `boats_to_watch: list[BoatToWatch] = Field(default_factory=list)`
- `RegattaBriefing` & `RegattaBriefingSynthesis`:
  - `strategic_considerations: StrategicConsiderations | None = None`

---

## 3. Deterministic Race Analytics Contract (`src/tools/results.py`)

```python
def compute_division_race_analytics(
    headers: list[str],
    rows: list[dict[str, str]],
    races_completed: int,
    *,
    boat_name: str | None = None,
    prior_races_completed: int | None = None,
) -> dict[str, Any]:
```

- Parses numeric race scores and status codes (`DNF`, `DNC`, `OCS`, `DSQ`, `RET`, `SCP`, `RDG`, etc.) plus official `Total`, `Pos`, and bracketed `TO` throwout values.
- Identifies `today_race_numbers` deterministically when `prior_races_completed` is known (`[prior_races_completed + 1 .. races_completed]`), or `None` when unknown.
- Computes per-race progression (`race_progression`) for every completed race `R 1..R m`:
  - Top 3 finishers (`podium`) and notable non-finish/penalty scores among contenders.
  - Cumulative gross standings after `R i` with exact `rank_delta` vs. `R i-1`.
  - Biggest climbers and sliders (`notable_movers`).
  - Target boat's finish, entering/exiting gross rank, rank delta, and throwout drop status (`target_boat_race`).
- Computes `target_boat_day_summary` when `boat_name` matches a row:
  - Entering rank/points (when `prior_races_completed > 0`), today's finishes, official current position and net points, dropped score/race label, `throwout_burned` flag, and exact `boat_ahead` / `boat_behind` gaps (including tie status).
- Computes `boats_to_watch_candidates`:
  - `leaders`: top 3 overall contenders with score lines and throwout quality.
  - `nearby_rivals`: up to 2 boats immediately ahead and 2 boats immediately behind the target boat (even if ranked outside the top 12) with exact point gaps and tie status.
  - `in_form_movers`: boats finishing top 5 in the most recent 1–2 races outside the top 3 overall.
- `filter_results_for_briefing(...)` accepts optional `prior_races_completed_by_division: dict[str, int] | None = None` and attaches `race_analytics` and `nearby_boat_rows` to each division dict.

---

## 4. Agent Tooling & Synthesis Rules (`src/agent/briefing_agent.py`)

- `_lookup_prior_races_completed(regatta_dir, day_number, boat_name)`:
  - For `day_number == 1`: returns `{}` with `prior_races_completed = 0` applied per division.
  - For `day_number > 1`: scans prior day's saved briefing JSON (`day_{N-1:02d}_*_end_of_day.json`, falling back to `day_{N:02d}_*_pre_day.json`) in `briefings/<boat_slug>/` then `briefings/` root to extract `{division: races_completed}`.
- Tool gating:
  - Expose `get_fleet_entries` on `pre_regatta` OR Day 1 `pre_day` (`request.phase == "pre_day" and not allow_results`) so Day 1 pre-race coaching has entered-boat context for `boats_to_watch` while Day 2+ `pre_day` keeps `get_fleet_entries` excluded and relies on `get_race_results`.
  - Keep `briefing.fleet_summary = None` whenever `request.phase != "pre_regatta"`.
- Stage 1 & Stage 2 rules:
  - `end_of_day`: populate `race_by_race_impact` (one `RaceImpactNote` per race sailed that day, or per completed race when the split is unknown) and `target_boat_day_impact` (only when `boat_name` is configured), strictly grounded in `race_analytics`.
  - `pre_day`: populate `strategic_considerations` (`coach_overview`, `weather_strategy`, `boats_to_watch`) grounded in weather forecast, NOAA tides/currents, course info, prior-day feedback, and `boats_to_watch_candidates` (Day 2+) or scratch sheet (Day 1).
- Deterministic post-Stage-2 enforcement:
  - Force `briefing.strategic_considerations = None` when `request.phase != "pre_day"`.
  - Strip `target_boat_day_impact` and `target_boat_impact` when `regatta.boat_name` is not configured.

---

## 5. Rendering & CLI (`src/render/briefing_renderer.py`, `briefing.html.j2`, `src/morning_briefing.py`)

- **`end_of_day` Standings & Race Results Recap**:
  - Render `target_boat_day_impact` inside/adjacent to the target boat highlight box.
  - Render `race_by_race_impact` as structured per-race impact entries showing race label, overall standings impact, and accented target-boat impact when present.
- **`pre_day` Strategic Considerations**:
  - Render on `pre_day` Page 1 directly after **Boat Setup & Tuning** and before **Previous Day Summary** (preserving all existing Page 1 relative section ordering).
  - Render in Markdown directly after Boat Setup & Tuning.
- **CLI Summary**:
  - Include a concise `"Strategic Brief"` row in `_print_briefing_summary` when `strategic_considerations` is populated.

---

## 6. Acceptance Criteria

1. Deterministic analytics accurately compute race-by-race podiums, gross rank deltas, `today_race_numbers`, throwout status, tiebreakers, target-boat day summary, and `boats_to_watch_candidates` (including nearby rivals outside top 12 and in-form latecomers).
2. `end_of_day` briefings populate and render `race_by_race_impact` (for each race sailed that day) and boat-specific `target_boat_day_impact` / `target_boat_impact` when `boat_name_focus` is set, while omitting boat-specific impact fields on boat-agnostic briefings.
3. `pre_day` briefings populate and render **Strategic Considerations** (weather tactical strategy + boats to watch on the water) in both Markdown and HTML Page 1, while `end_of_day` and `pre_regatta` omit it.
4. Day 1 `pre_day` exposes `get_fleet_entries` for competitor awareness while keeping `fleet_summary = None` and `results_recap = []`; Day 2+ `pre_day` keeps `get_fleet_entries` hidden and uses `get_race_results`.
5. Pre-existing `.json` briefings validate and render cleanly without errors, and the full offline test suite passes with zero regressions.
